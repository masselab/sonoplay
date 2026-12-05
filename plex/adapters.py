# SPDX-License-Identifier: GPL-3.0-or-later
#
# Original work Copyright (C) 2021 songchenwen
# Modified work Copyright (C) 2025 plexdlnaplayer-enhanced contributors
#
# This file is part of plexdlnaplayer-enhanced, a fork of plexdlnaplayer.
# Original project: https://github.com/songchenwen/plexdlnaplayer
#
# Modifications from original:
#   - Added virtual device support and fan-out orchestration
#   - Enhanced state management with operation-in-progress protection
#   - Added transport operation debouncing for Sonos compatibility
#   - Improved error handling and timeout management
#   - Added timezone-aware datetime handling
#   - Extended metadata extraction for enhanced UI
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import html
import logging
import math
import random
from threading import Thread, current_thread
import time
from typing import TYPE_CHECKING, Optional, Protocol, TypedDict
import weakref

import aiohttp
from dotmap import DotMap
from starlette.datastructures import QueryParams

from plex.play_queue import PlayQueue
from settings import settings
from utils import XmlValue, convert_volume, extract_value, g, parse_timedelta, pms_header

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from dlna.dlna_device import DlnaDevice
    from dlna.virtual.devices import VirtualDlnaDevice


class PlexLibInfoDict(TypedDict):
    protocol: str
    address: str
    port: int | str
    machineIdentifier: str


class WaitStateChangeEntry(TypedDict):
    event: asyncio.Event
    interesting_fields: list[str] | None


class TransportStateOverride(TypedDict):
    state: str
    current_uri: str


class StatsSnapshotDict(TypedDict):
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    status: str
    ip: str


class AdapterStateDict(TypedDict, total=False):
    state: str | None
    time: int
    volume: int | None
    mute: str
    shuffle: int
    repeat: int
    duration: int
    key: str
    ratingKey: str
    containerKey: str
    playQueueID: int | str
    playQueueVersion: int
    playQueueItemID: int | str
    title: str | None
    artist: str | None
    album: str | None
    thumb: str | None
    art: str | None
    grandparentThumb: str | None
    parentThumb: str | None
    protocol: str
    address: str
    port: int | str
    machineIdentifier: str
    itemType: str


PmsStateDict = TypedDict(
    "PmsStateDict",
    {
        "state": str | None,
        "ratingKey": str,
        "key": str,
        "time": int,
        "duration": int,
        "playQueueItemID": int | str,
        "shuffle": int,
        "repeat": int,
        "containerKey": str,
        "X-Plex-Token": str,
    },
    total=False,
)


class StateChangeCallback(Protocol):
    def __call__(
        self,
        changed_state: DotMap,
        *,
        polled_transport: tuple[str, str] | None = None,
    ) -> None: ...


adapters: dict[str, "PlexDlnaAdapter"] = {}
_adapters_lock = asyncio.Lock()

_stats_io_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stats-io")


def _persist_stats[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> None:
    _stats_io_executor.submit(fn, *args, **kwargs)


async def adapter_by_device(
    device: "DlnaDevice | VirtualDlnaDevice",
    query_params: QueryParams | None = None,
) -> "PlexDlnaAdapter":
    async with _adapters_lock:
        a = adapters.get(device.uuid, None)
        if a is None:
            a = PlexDlnaAdapter(device, query_params)
            adapters[device.uuid] = a
        elif query_params is not None:
            a.plex_lib.update(query_params)
        return a


async def remove_adapter(adapter: "PlexDlnaAdapter") -> None:
    async with _adapters_lock:
        if adapter.dlna.uuid in adapters:
            plex_tv_task = getattr(adapter, '_plex_tv_task', None)
            if plex_tv_task is not None and not plex_tv_task.done():
                plex_tv_task.cancel()
            if hasattr(adapter, 'state') and adapter.state is not None:
                adapter.state.shutdown()
            del adapters[adapter.dlna.uuid]


class PlexLib:

    def __init__(self) -> None:
        self.protocol: str = ''
        self.address: str = ''
        self.port: int | str = ''
        self.token: str = ''
        self.machine_id: str = ''
        self.client_identifier: str = ''
        self.device: DlnaDevice | VirtualDlnaDevice | None = None

    def build_url(self, resource: str, token: bool = True) -> str:
        if settings.pms_address:
            url = f"http://{settings.pms_address}:{self.port}{resource}"
        else:
            url = f"{self.protocol}://{self.address}:{self.port}{resource}"
        if token:
            if "?" in resource:
                url += f"&X-Plex-Token={self.token}"
            else:
                url += f"?X-Plex-Token={self.token}"
        return url

    def update(self, query: QueryParams | None) -> None:
        if query is None:
            return
        self.protocol = query.get("protocol", self.protocol)
        self.address = query.get("address", self.address)
        port_raw = query.get("port")
        if port_raw is not None:
            self.port = int(port_raw)
        elif self.port != '':
            self.port = int(self.port)
        self.token = query.get("token", self.token)
        self.machine_id = query.get("machineIdentifier", self.machine_id)
        self.client_identifier = query.get("clientIdentifier", self.client_identifier)

    def request_headers(self, *, accept_json: bool = False) -> dict[str, str]:
        headers = {}
        if accept_json:
            headers["Accept"] = "application/json"
        client_identifier = self.client_identifier or getattr(self.device, "uuid", None) or self.machine_id
        if client_identifier:
            headers["X-Plex-Client-Identifier"] = client_identifier
        product = getattr(settings, "product", None)
        if product:
            headers.setdefault("X-Plex-Product", product)
        version = getattr(settings, "version", None)
        if version:
            headers.setdefault("X-Plex-Version", version)
        platform = getattr(settings, "platform", None)
        if platform:
            headers.setdefault("X-Plex-Platform", platform)
        platform_version = getattr(settings, "platform_version", None)
        if platform_version:
            headers.setdefault("X-Plex-Platform-Version", platform_version)
        device_name = getattr(self.device, "name", None) or getattr(settings, "client_device_name", None) or product
        if device_name:
            headers.setdefault("X-Plex-Device-Name", device_name)
        descriptor = (
            getattr(settings, "client_model", None)
            or getattr(self.device, "model", None)
            or getattr(self.device, "name", None)
            or product
        )
        device_header = getattr(settings, "client_device", None) or descriptor
        if device_header:
            headers.setdefault("X-Plex-Device", device_header)
        if descriptor:
            headers.setdefault("X-Plex-Model", descriptor)
        client_profile = getattr(settings, "client_profile", None)
        if client_profile:
            headers.setdefault("X-Plex-Client-Profile-Name", client_profile)
        headers.setdefault("X-Plex-Provides", "player,pubsub-player")
        return headers

    def get_info(self) -> PlexLibInfoDict:
        return {
            "protocol": self.protocol,
            "address": self.address,
            "port": self.port,
            "machineIdentifier": self.machine_id,
        }

    def get_queue(self, container_key: str) -> PlayQueue:
        return PlayQueue(container_key, self)

    def get_timeline(self) -> str:
        return self.build_url("/:/timeline", token=False)


def _normalize_uri(uri: str | None) -> str:
    """Return a comparable form of a renderer-reported URI.

    Some renderers (HEOS) report the URI back HTML-escaped (``&amp;``), so a
    raw string comparison would mistake our own track for a foreign one.
    """
    if not uri:
        return ""
    return html.unescape(uri).strip()


class DlnaState:
    changing_attrs = ("state", "volume", "elapsed", "current_uri", "current_track_duration", "muted")

    def __init__(self, adapter: "PlexDlnaAdapter", state_change_callback: StateChangeCallback | None = None) -> None:
        self.adapter = adapter
        self.dlna = adapter.dlna
        self._state: str | None = None
        self._volume: int | None = None
        self._elapsed: int = 0
        self._current_uri: str | None = None
        self._current_track_duration: int | None = None
        self._muted: bool | None = None

        self.looping_thread: Thread | None = None
        self._thread_should_stop = False
        self.running_loop: asyncio.AbstractEventLoop | None = None
        self.state_change_callback = state_change_callback
        self._changed_state: DotMap | None = None
        self.change_session_lock: asyncio.Lock | None = None
        self._check_all_next_loop = False
        self.looping_wait_event: asyncio.Event | None = None
        self.last_access_time = datetime.now(UTC)
        self.start_looping()

    def start_looping(self) -> None:
        if self.looping_thread is not None and self.looping_thread.is_alive():
            return
        if self.looping_thread is not None and not self.looping_thread.is_alive():
            try:
                self.looping_thread.join(timeout=0)
            except Exception as e:
                logger.debug("Expected cleanup error joining thread: %s", e)
            logger.info("%s state restarting loop thread", self.dlna)
        self._thread_should_stop = False
        self.running_loop = None
        self.looping_wait_event = None
        self.change_session_lock = None
        logger.info("%s state start looping", self.dlna)
        loop_thread = Thread(target=self.background_loop,
                              name=f"Dlna State Thread {str(self.dlna)}",
                              daemon=True)
        loop_thread.start()
        self.looping_thread = loop_thread

    def background_loop(self) -> None:
        # Keep a LOCAL reference to the loop so the finally block can always
        # close it even if _check_loop sets self.running_loop = None before
        # returning (which was causing close() to be called on None, leaking
        # all of the uvloop libuv FDs: epoll, eventfd, and pipe pairs).
        loop = asyncio.new_event_loop()
        self.running_loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._check_loop())
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                if pending:
                    for task in pending:
                        task.cancel()
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            finally:
                self.running_loop = None
                loop.close()

    def begin_change_session(self) -> None:
        self._changed_state = DotMap()

    def end_change_session(self) -> DotMap | None:
        s = self._changed_state
        self._changed_state = None
        return s

    def _wakeup_loop(self) -> None:
        loop = self.running_loop
        event = self.looping_wait_event
        if loop is None or event is None:
            return
        if loop.is_closed():
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is loop:
            event.set()
        elif loop.is_running():
            loop.call_soon_threadsafe(event.set)

    @property
    def check_all_next_loop(self) -> bool:
        return self._check_all_next_loop

    @check_all_next_loop.setter
    def check_all_next_loop(self, value: bool) -> None:
        if self._check_all_next_loop == value:
            return
        self._check_all_next_loop = value
        if value:
            self._wakeup_loop()

    def _record_change[T](self, key: str, old_value: T, value: T) -> None:
        if old_value != value and self._changed_state is not None:
            self._changed_state[key] = value
            self._changed_state.old[key] = old_value

    @property
    def state(self) -> str | None:
        return self._state

    @state.setter
    def state(self, value: str | None) -> None:
        self._record_change("state", self._state, value)
        self._state = value

    @property
    def volume(self) -> int | None:
        return self._volume

    @volume.setter
    def volume(self, value: int | None) -> None:
        self._record_change("volume", self._volume, value)
        self._volume = value

    @property
    def elapsed(self) -> int:
        return self._elapsed

    @elapsed.setter
    def elapsed(self, value: int) -> None:
        self._record_change("elapsed", self._elapsed, value)
        self._elapsed = value

    @property
    def current_uri(self) -> str | None:
        return self._current_uri

    @current_uri.setter
    def current_uri(self, value: str | None) -> None:
        self._record_change("current_uri", self._current_uri, value)
        self._current_uri = value

    @property
    def current_track_duration(self) -> int | None:
        return self._current_track_duration

    @current_track_duration.setter
    def current_track_duration(self, value: int | None) -> None:
        self._record_change("current_track_duration", self._current_track_duration, value)
        self._current_track_duration = value

    @property
    def muted(self) -> bool | None:
        return self._muted

    @muted.setter
    def muted(self, value: bool | None) -> None:
        self._record_change("muted", self._muted, value)
        self._muted = value

    def touch_access_time(self) -> None:
        """Explicitly mark that a client is actively using this device's state.

        Call this from adapter code when handling user-initiated actions
        (polling, playback control) to keep the state loop running at high frequency.
        """
        self.last_access_time = datetime.now(UTC)
        self._wakeup_loop()

    def __del__(self) -> None:
        self._thread_should_stop = True

    def shutdown(self) -> None:
        """Cleanly stop the background polling thread.

        This method is idempotent - safe to call multiple times.
        Wakes any sleeping thread to ensure prompt shutdown.
        """
        if self._thread_should_stop:
            return  # Already shutting down

        self._thread_should_stop = True

        # Wake the thread if it's sleeping
        running_loop = getattr(self, "running_loop", None)
        looping_event = getattr(self, "looping_wait_event", None)

        if running_loop is not None and not running_loop.is_closed():
            def _wake() -> None:
                if looping_event is not None:
                    looping_event.set()
            try:
                running_loop.call_soon_threadsafe(_wake)
            except RuntimeError:
                # Loop already closed
                pass
        elif looping_event is not None:
            looping_event.set()

        # Wait for thread to finish
        if self.looping_thread is not None and self.looping_thread.is_alive():
            self.looping_thread.join(timeout=2.0)

    def __repr__(self) -> str:
        return f"{self.dlna.name}: state {self.state} {self.elapsed} {self.volume} " \
               f"{self.muted} {self.current_track_duration} {self.current_uri}"

    async def check(self, client: aiohttp.ClientSession, check_count: int = 0) -> None:
        position_check_count = 1
        volume_check_count = 12
        state_check_count = 10
        muted_check_count = 51
        checks = []
        results = []
        position_info = DotMap()
        state = DotMap()
        volume = DotMap()
        muted = DotMap()
        if check_count % position_check_count == 0 or self.check_all_next_loop:
            checks.append(self.dlna.GetPositionInfo(client=client))
            results.append(position_info)
        operation_id = self.adapter._active_operation_id
        if (
            check_count % state_check_count == 0
            or operation_id
            or self.state == "TRANSITIONING"
            or self.check_all_next_loop
        ):
            checks.append(self.dlna.GetTransportInfo(client=client))
            results.append(state)
        if check_count % volume_check_count == 0 or self.check_all_next_loop:
            checks.append(self.dlna.GetVolume(client=client))
            results.append(volume)
        if check_count % muted_check_count == 0:
            checks.append(self.dlna.GetMute(client=client))
            results.append(muted)
        if self.check_all_next_loop:
            self.check_all_next_loop = False
        # return_exceptions=True so one flaky UPnP reply doesn't discard the
        # whole poll cycle's results (position, state, volume, mute).
        for idx, r in enumerate(await asyncio.gather(*checks, return_exceptions=True)):
            if isinstance(r, BaseException):
                if __debug__:
                    logger.debug("dlna %s state loop error: %s", self.dlna.name, str(r))
                continue
            results[idx].result = r
        self.begin_change_session()
        polled_uri = None
        polled_state = None
        if position_info and position_info.result:
            position_info = position_info.result
            polled_uri = position_info.TrackURI
            self.elapsed = int(parse_timedelta(position_info.RelTime).total_seconds() * 1000)
            self.current_uri = position_info.TrackURI
            self.current_track_duration = int(
                parse_timedelta(position_info.TrackDuration).total_seconds() * 1000)
            if not state and not self._changed_state and self.state in ("TRANSITIONING", "PLAYING"):
                if __debug__:
                    logger.debug("dlna %s no elapsed change? retry state", self.dlna.name)
                try:
                    state.result = await self.dlna.GetTransportInfo(client=client)
                except Exception:
                    logger.exception("Unexpected error retrying GetTransportInfo")
        if state and state.result:
            state = state.result
            polled_state = state.CurrentTransportState
            if isinstance(polled_state, str) and polled_state:
                self.state = polled_state
        if volume and volume.result:
            volume_info = volume.result
            volume_value = extract_value(getattr(volume_info, 'CurrentVolume', None))
            if isinstance(volume_value, (int, float, str)):
                try:
                    parsed_volume = int(volume_value)
                except (TypeError, ValueError):
                    parsed_volume = self.dlna.volume_min
            else:
                parsed_volume = self.dlna.volume_min
            self.volume = convert_volume(parsed_volume, self.dlna.volume_max, self.dlna.volume_min, 100, 0, 1)
        if muted and muted.result:
            muted_info = muted.result
            muted_value = extract_value(getattr(muted_info, 'CurrentMute', None))
            if isinstance(muted_value, str):
                muted_value = muted_value.lower() in ("1", "true", "yes")
            self.muted = bool(muted_value)
        changed_state = self.end_change_session()
        if self.state_change_callback and changed_state is not None:
            # State deltas omit unchanged fields. During a track switch, keep
            # the URI and transport state that this poll actually observed.
            if operation_id and operation_id == self.adapter._active_operation_id and polled_uri and polled_state:
                self.state_change_callback(changed_state, polled_transport=(polled_uri, polled_state))
            elif changed_state:
                self.state_change_callback(changed_state)

    @property
    def loop_interval(self) -> float:
        if self.state in ("PLAYING", "TRANSITIONING"):
            return 0.8
        if datetime.now(UTC) - self.last_access_time >= timedelta(seconds=90):
            return settings.adapter_idle_interval
        if self.state in ("STOPPED", "NO_MEDIA_PRESENT", None):
            # Watched but idle: no position to track, relax the SOAP chatter.
            # Commands wake the loop immediately via looping_wait_event.
            return 5.0
        return 0.8

    async def wait_for_next_loop(self) -> None:
        if self.looping_wait_event is None:
            return
        try:
            await asyncio.wait_for(self.looping_wait_event.wait(), timeout=self.loop_interval)
        except TimeoutError:
            pass
        except Exception as e:
            logger.debug("Expected cleanup error during loop wait: %s", e)
        self.looping_wait_event.clear()

    async def _check_loop(self) -> None:
        logger.debug("state loop %s begin in %s", self.dlna.name, current_thread().name)
        if self.change_session_lock is None:
            self.change_session_lock = asyncio.Lock()
        if self.looping_wait_event is None:
            self.looping_wait_event = asyncio.Event()
        async with aiohttp.ClientSession() as client:
            check_count = 0
            one_batch_count = 500
            while not self._thread_should_stop:
                async with self.change_session_lock:
                    await self.check(client, check_count=check_count)
                check_count += 1
                if check_count > one_batch_count:
                    check_count = 0
                await self.wait_for_next_loop()
        logger.debug("%s state loop stopped", self.dlna.name)

    def update(self, state: str = "", uri: str | None = "", position: str = "") -> None:
        elapsed: int | str = ""
        if position:
            elapsed = int(parse_timedelta(position).total_seconds() * 1000)
        if (
            (state == "" or self.state == state)
            and (uri == "" or self.current_uri == uri)
            and (elapsed == "" or self.elapsed == elapsed)
        ):
            return
        loop_obj = self.running_loop
        loop_alive = self.looping_thread is not None and self.looping_thread.is_alive()
        loop_ready = loop_alive and loop_obj is not None and not loop_obj.is_closed()
        if not loop_ready:
            self.start_looping()
            self._apply_update_without_loop(state=state, uri=uri, elapsed=elapsed)
            return
        assert loop_obj is not None
        if current_thread() == self.looping_thread:
            loop_obj.create_task(self.update_in_thread(state=state, uri=uri, elapsed=elapsed))
        else:
            asyncio.run_coroutine_threadsafe(self.update_in_thread(state=state, uri=uri, elapsed=elapsed),
                                             loop_obj)

    async def update_in_thread(
        self,
        state: str | None = "",
        uri: str | None = "",
        elapsed: int | str = "",
    ) -> None:
        next_state = self.state if state == "" else state
        next_uri = self.current_uri if uri == "" else uri
        next_elapsed = self.elapsed if elapsed == "" else int(elapsed)
        if self.state == next_state and self.current_uri == next_uri and self.elapsed == next_elapsed:
            return
        if __debug__:
            logger.debug("%s real update state from sub %s %s %s", self.dlna.name, next_state, next_uri, next_elapsed)
        if self.change_session_lock is None:
            self.change_session_lock = asyncio.Lock()
        async with self.change_session_lock:
            if __debug__:
                logger.debug(
                    "%s real update state from sub in lock %s %s %s", self.dlna.name, next_state, next_uri, next_elapsed
                )
            self.begin_change_session()
            self.state = next_state
            self.current_uri = next_uri
            self.elapsed = next_elapsed
            changed = self.end_change_session()
            if changed and self.state_change_callback:
                self.state_change_callback(changed)

    def _apply_update_without_loop(
        self,
        state: str | None = "",
        uri: str | None = "",
        elapsed: int | str = "",
    ) -> None:
        next_state = self.state if state == "" else state
        next_uri = self.current_uri if uri == "" else uri
        next_elapsed = self.elapsed if elapsed == "" else int(elapsed)
        if self.state == next_state and self.current_uri == next_uri and self.elapsed == next_elapsed:
            return
        if __debug__:
            logger.debug(
                "%s applying state update without loop %s %s %s", self.dlna.name, next_state, next_uri, next_elapsed
            )
        self.begin_change_session()
        self.state = next_state
        self.current_uri = next_uri
        self.elapsed = next_elapsed
        changed = self.end_change_session()
        if changed and self.state_change_callback:
            self.state_change_callback(changed)


class PlexDlnaAdapter:

    def __init__(self, dlna: "DlnaDevice | VirtualDlnaDevice", query: QueryParams | None = None) -> None:
        logger.info("init adapter for %s in thread %s", dlna, current_thread().name)
        self.dlna = dlna
        self.plex_lib = PlexLib()
        self.plex_lib.device = self.dlna
        if query is not None:
            self.plex_lib.update(query)
        if not self.plex_lib.client_identifier:
            self.plex_lib.client_identifier = self.dlna.uuid
        self.queue: PlayQueue | None = None
        self.state: DlnaState = DlnaState(self, self.state_changed_callback)
        self.shuffle = 0
        self.plex_bind_token = settings.get_token_for_uuid(self.dlna.uuid)
        self.no_notice = False
        self.loop = asyncio.get_running_loop()
        self.wait_state_change_events: list[WaitStateChangeEntry] = []
        self.delay_stop_state_looping_task: asyncio.Task[None] | None = None
        self.waiting_sub = 0
        self.current_track_info: DotMap | None = None
        stored_stats = settings.get_device_stats(self.dlna.uuid)
        self.stats_play_count: int = stored_stats.get('play_count', 0)
        self.stats_play_duration_ms: int = stored_stats.get('play_duration_ms', 0)
        self.stats_session_start: datetime | None = None
        self._controlled_by_virtual_device = False
        self._virtual_controller_ref: weakref.ReferenceType[VirtualDlnaDevice] | None = None
        self._transport_lock = asyncio.Lock()
        self._operation_sequence = 0
        self._active_operation_id = 0
        self._active_target_uri: str | None = None
        self._active_operation_event: asyncio.Event | None = None
        self._active_operation_uri_confirmed = False
        self._active_operation_state_ready = False
        self._active_operation_state_confirmed = False
        self._active_operation_target_paused = False
        self._transport_state_override: TransportStateOverride | None = None
        self._transport_settle_timeout = 6.0
        self._transport_max_attempts = 3
        self._suppress_auto_next = False
        self._transport_cancel_requested = False
        self._last_operation_finish_time: float | None = None
        self._post_operation_protection_window = 2.0
        self._last_finished_target_uri: str | None = None
        self._in_false_stop_recovery = False
        self._auto_next_in_flight = False
        self._seen_playing_since_operation = False
        self._operation_start_time: float | None = None
        self._requested_volume: int | None = None
        self._requested_volume_until: float = 0.0
        self._volume_lock: asyncio.Lock | None = None
        self._pending_volume: int | None = None
        self._plex_tv_task: asyncio.Task[None] | None = None

    async def _with_no_notice(self, coro: Awaitable[None]) -> None:
        """Wrap a coroutine so no_notice is True while it runs on the main loop."""
        self.no_notice = True
        try:
            await coro
        finally:
            self.no_notice = False
            self._auto_next_in_flight = False

    def _start_transport_operation(self, target_uri: str) -> int:
        self._operation_sequence += 1
        self._active_operation_id = self._operation_sequence
        self._active_target_uri = target_uri
        self._active_operation_event = asyncio.Event()
        self._active_operation_uri_confirmed = False
        self._active_operation_state_ready = False
        self._active_operation_state_confirmed = False
        self._active_operation_target_paused = False
        self._transport_state_override = {
            "state": "TRANSITIONING",
            "current_uri": target_uri
        }
        self._suppress_auto_next = False
        # Reset premature STOPPED tracking
        self._seen_playing_since_operation = False
        self._operation_start_time = time.monotonic()
        logger.debug("%s transport operation %d started for %s", self.dlna.name, self._active_operation_id, target_uri)
        return self._active_operation_id

    def _finish_transport_operation(self, operation_id: int) -> None:
        if self._active_operation_id != operation_id:
            return
        logger.debug("%s transport operation %d finished", self.dlna.name, operation_id)
        # Record finish time and URI for post-operation protection
        self._last_operation_finish_time = time.monotonic()
        self._last_finished_target_uri = self._active_target_uri
        # Clear active operation state
        self._active_operation_id = 0
        self._active_target_uri = None
        self._active_operation_event = None
        self._active_operation_uri_confirmed = False
        self._active_operation_state_ready = False
        self._active_operation_state_confirmed = False
        self._active_operation_target_paused = False
        self._transport_state_override = None

    def _should_ignore_premature_stopped(self, changed_state: DotMap) -> bool:
        """Check if STOPPED state should be ignored as premature.

        Many devices (Sony, Denon, recent TVs) emit STOPPED immediately after
        SetAVTransportURI but before Play command is sent. This causes the
        event subscription to be closed prematurely.

        Source: LMS-uPnP #63, go2tv #43

        Returns True if STOPPED should be ignored.
        """
        # Only check during active transport operations
        if self._active_operation_id == 0:
            return False

        # Only filter STOPPED state changes
        if 'state' not in changed_state or changed_state.state != "STOPPED":
            return False

        # Check quirk setting
        from dlna.quirks import get_device_quirks
        quirks = get_device_quirks(self.dlna)
        if not quirks.get("ignore_premature_stopped", True):
            return False

        # If we've seen PLAYING, STOPPED is legitimate
        if self._seen_playing_since_operation:
            return False

        # Safety timeout: if operation started >10s ago, accept STOPPED
        if self._operation_start_time:
            elapsed = time.monotonic() - self._operation_start_time
            if elapsed > 10.0:
                logger.debug("%s accepting STOPPED after %.1fs timeout", self.dlna.name, elapsed)
                return False

        logger.debug("%s ignoring premature STOPPED (no PLAYING seen yet)", self.dlna.name)
        return True

    def _check_post_operation_false_stop(self, changed_state: DotMap) -> bool:
        """
        Detect and recover from spurious STOPPED state immediately after transport operation.

        Sonos devices sometimes report PLAYING briefly, then STOPPED, causing playback
        to get stuck. This method detects when:
        1. State changed from PLAYING to STOPPED
        2. We recently finished a transport operation (within protection window)
        3. The track just started (elapsed is very low)

        When detected, it triggers a retry of the current track.
        Returns True if false stop was detected and handled, False otherwise.
        """
        # Don't re-trigger while a recovery is already in progress
        if self._in_false_stop_recovery:
            return False

        # Only check for PLAYING -> STOPPED transitions
        if 'state' not in changed_state:
            return False
        if changed_state.state != "STOPPED":
            return False
        if changed_state.old.get('state') != "PLAYING":
            return False

        # Check if we're within the post-operation protection window
        if self._last_operation_finish_time is None:
            return False

        time_since_finish = time.monotonic() - self._last_operation_finish_time
        if time_since_finish > self._post_operation_protection_window:
            return False

        elapsed = self.state.elapsed or 0
        duration = self.state.current_track_duration or 0

        if elapsed > 5000 and duration > 0 and (duration - elapsed) > 5000:
            return False

        logger.info(
            "%s detected false STOP %.2fs after transport operation (elapsed=%dms, duration=%dms), triggering recovery",
            self.dlna.name,
            time_since_finish,
            elapsed,
            duration,
        )

        # Clear the finish time to prevent infinite retry loops
        self._last_operation_finish_time = None

        # Suppress auto-next during recovery and guard against re-trigger
        self._suppress_auto_next = True
        self._in_false_stop_recovery = True

        # Schedule recovery: replay the current track
        async def recover_playback() -> None:
            try:
                if self.queue is not None:
                    logger.info("%s recovery: replaying current track", self.dlna.name)
                    await self.play_selected_queue_item()
                else:
                    logger.info("%s recovery: no queue, cannot replay", self.dlna.name)
            finally:
                self._suppress_auto_next = False
                self._in_false_stop_recovery = False

        asyncio.run_coroutine_threadsafe(recover_playback(), self.loop)
        return True

    def attach_virtual_controller(self, controller: "VirtualDlnaDevice") -> None:
        self._virtual_controller_ref = weakref.ref(controller)
        self._controlled_by_virtual_device = True

    def detach_virtual_controller(self, controller: "VirtualDlnaDevice") -> None:
        if self._virtual_controller_ref is None:
            return
        current = self._virtual_controller_ref()
        if current is controller:
            self._virtual_controller_ref = None
            self._controlled_by_virtual_device = False

    def virtual_controller(self) -> Optional["VirtualDlnaDevice"]:
        if self._virtual_controller_ref is None:
            return None
        return self._virtual_controller_ref()

    def check_auto_next(self, changed: DotMap) -> bool:
        # Skip auto-next logic when a virtual device is orchestrating playback for this member
        if self._controlled_by_virtual_device:
            return False
        if self._suppress_auto_next:
            return False
        if self._auto_next_in_flight:
            return False
        if self._active_operation_id:
            return False
        queue = self.queue
        if queue is None:
            return False
        if changed.state and changed.state != "PLAYING" and changed.old.state == "TRANSITIONING":
            return False

        async def auto_next() -> None:
            if queue.repeat == 1:
                await self.play_selected_queue_item()
            elif queue.repeat == 2 and \
                    (await queue.selected_offset()) >= (await queue.total_count() - 1) and \
                    self.shuffle == 0:
                await queue.set_selected_offset(0)
                await self.play_selected_queue_item()
            else:
                await self.next()

        if (
            self.state.current_uri is not None
            and not changed.state
            and not changed.current_uri
            and self.current_track_info
        ):
            if (
                changed.elapsed == 0 < changed.old.elapsed <= self.current_track_info.duration
                and self.current_track_info.duration - changed.old.elapsed <= 2000
            ) or (
                changed.elapsed
                and changed.elapsed > changed.old.elapsed
                and self.current_track_info.duration // 1000 * 1000
                <= changed.elapsed
                <= self.current_track_info.duration
            ):
                logger.info("auto next stopped %s, elapsed: %s -> %s, %s",
                            self.state.state, changed.old.elapsed, changed.elapsed, self.current_track_info.duration)
                # Set no_notice and auto_next flag IMMEDIATELY (before scheduling)
                # to prevent the subscriber from reporting STOPPED to Plex,
                # which would cause Plex to send a stale stop command that
                # kills the auto-next playback.
                self.no_notice = True
                self._auto_next_in_flight = True
                self.state.update(state="TRANSITIONING", uri=None)
                asyncio.run_coroutine_threadsafe(self._with_no_notice(auto_next()), self.loop)
                return True
        elif not changed.current_uri and changed.old.state == "PLAYING" and changed.state == "STOPPED":
            # _suppress_auto_next guards intentional stops (set by stop()); when the
            # device stops naturally we can't rely on elapsed because Sonos resets it
            # to 0 before we poll it, making the old `<= 1ms` check unreachable.
            logger.info("auto next transitioning %s %s (elapsed=%s duration=%s)",
                        changed.old.state, changed.state, self.state.elapsed, self.state.current_track_duration)
            self.no_notice = True
            self._auto_next_in_flight = True
            self.state.update(state="TRANSITIONING", uri=None)
            asyncio.run_coroutine_threadsafe(self._with_no_notice(auto_next()), self.loop)
            return True
        return False

    def _set_active_operation_event(self) -> None:
        event = self._active_operation_event
        if event is None or self.loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if (
            running_loop is self.loop
            or not isinstance(self.loop, asyncio.AbstractEventLoop)
            or not self.loop.is_running()
        ):
            event.set()
        else:
            self.loop.call_soon_threadsafe(event.set)

    def state_changed_callback(
        self,
        changed_state: DotMap,
        *,
        polled_transport: tuple[str, str] | None = None,
    ) -> None:
        if self.loop.is_closed():
            return
        if changed_state and (__debug__ or 'elapsed' not in changed_state.keys() or len(changed_state.keys()) > 2 or
                              not (0 <= changed_state.elapsed - changed_state.old.elapsed <= 1000)):
            logger.debug("%s state change notified %s", self.dlna.name, changed_state.toDict())

        reported_uri, reported_state = polled_transport or (
            changed_state.get("current_uri"),
            changed_state.get("state"),
        )
        playing_other_uri = (
            self._active_operation_id and reported_state in ("PLAYING", "PAUSED_PLAYBACK")
            and reported_uri and reported_uri != self._active_target_uri
        )
        if playing_other_uri:
            self._active_operation_state_ready = False
            logger.debug("%s ignoring %s for previous URI during transport operation %d",
                         self.dlna.name, reported_state, self._active_operation_id)
        elif reported_state == "PLAYING":
            self._seen_playing_since_operation = True

        # Check for premature STOPPED that should be ignored (LMS-uPnP #63, go2tv #43)
        if self._should_ignore_premature_stopped(changed_state):
            # The STOPPED a device reports right after SetAVTransportURI can
            # come in the same change as the target URI. Record the URI, or
            # the operation never sees it confirmed and reloads the track
            # once the settle timeout expires.
            if self._active_operation_id and changed_state.get('current_uri') == self._active_target_uri:
                self._active_operation_uri_confirmed = True
            self.state.update(state="TRANSITIONING")
            return

        if self._active_operation_id:
            if reported_uri and reported_uri == self._active_target_uri:
                self._active_operation_uri_confirmed = True
                if self._active_operation_state_ready and not self._active_operation_state_confirmed:
                    self._active_operation_state_confirmed = True
                    self._set_active_operation_event()
                    logger.debug("%s transport operation %d uri confirmed", self.dlna.name, self._active_operation_id)
                    self._transport_state_override = None
            elif 'current_uri' in changed_state:
                if (
                    changed_state.current_uri is None
                    and changed_state.old.get("current_uri") == self._active_target_uri
                ):
                    logger.debug("%s ignoring transient URI clear during active transport operation", self.dlna.name)
                    self.state.update(uri=self._active_target_uri)
                    return
                elif changed_state.current_uri and changed_state.current_uri != self._active_target_uri:
                    if changed_state.old.get('current_uri') == self._active_target_uri:
                        if self._active_operation_uri_confirmed:
                            # Device previously confirmed our target URI, then reverted —
                            # genuine rejection.  Check if the original track was already
                            # un-playable (high-bitrate) to decide whether to skip.
                            if (
                                self.queue is not None
                                and hasattr(self, "current_track_info")
                                and self.current_track_info
                            ):
                                if not self.queue.is_track_playable(self.current_track_info):
                                    logger.warning(
                                        "%s device rejected track even after transcode attempt, skipping to next",
                                        self.dlna.name,
                                    )
                                    self._active_operation_id = 0
                                    self._active_operation_event = None
                                    self._transport_state_override = None
                                    asyncio.run_coroutine_threadsafe(self.next(), self.loop)
                                    return
                        else:
                            # URI was never confirmed by the device — this "reversion"
                            # is a phantom from our internal state update racing with
                            # the polling cycle.  Restore the target and keep waiting.
                            logger.debug(
                                "%s ignoring phantom URI reversion (device never confirmed target)", self.dlna.name
                            )
                        logger.debug(
                            "%s reverting URI %s -> restoring target %s",
                            self.dlna.name,
                            changed_state.current_uri,
                            self._active_target_uri,
                        )
                        self.state.update(uri=self._active_target_uri)
                        return
                    if __debug__:
                        logger.debug(
                            "%s received uri %s while targeting %s",
                            self.dlna.name,
                            changed_state.current_uri,
                            self._active_target_uri,
                        )
            if not playing_other_uri and reported_state in ("PLAYING", "PAUSED_PLAYBACK"):
                self._active_operation_state_ready = True
                if self._active_operation_uri_confirmed and not self._active_operation_state_confirmed:
                    self._active_operation_state_confirmed = True
                    self._set_active_operation_event()
                    logger.debug("%s transport operation %d state confirmed", self.dlna.name, self._active_operation_id)
                    self._transport_state_override = None
            elif changed_state.get('state') == "STOPPED" and not self._active_operation_state_confirmed:
                logger.debug("%s ignoring STOP during active transport operation", self.dlna.name)
                self.state.update(state="TRANSITIONING")
                return
        if self._is_external_takeover(reported_uri):
            self._detach_for_external_takeover()
            return
        if not changed_state:
            return
        # Post-operation protection: detect spurious STOPPED immediately after operation finish
        if self._check_post_operation_false_stop(changed_state):
            return
        n = self.check_auto_next(changed_state)
        if not n:
            asyncio.run_coroutine_threadsafe(self.state_changed(changed_state), self.loop)

    def _is_external_takeover(self, reported_uri: str | None) -> bool:
        """Tell whether another source (Spotify, AirPlay, the vendor app...) took over the renderer.

        True only when we are idle between our own transport operations and the
        renderer reports a URI different from the last track we started.
        """
        if (
            self._active_operation_id
            or self._auto_next_in_flight
            or self._in_false_stop_recovery
            or self._controlled_by_virtual_device
            or self.queue is None
            or not self._last_finished_target_uri
        ):
            return False
        reported = _normalize_uri(reported_uri)
        return bool(reported) and reported != _normalize_uri(self._last_finished_target_uri)

    def _detach_for_external_takeover(self) -> None:
        """Drop the Plex session without calling Stop, so the new source keeps playing."""
        logger.info("%s external playback detected, detaching Plex session", self.dlna.name)
        self.queue = None
        self.current_track_info = None
        self._last_finished_target_uri = None
        self._last_operation_finish_time = None
        self._suppress_auto_next = True
        self._release_state_waiters()
        asyncio.run_coroutine_threadsafe(self._notify_session_detached(), self.loop)

    def _release_state_waiters(self) -> None:
        while self.wait_state_change_events:
            self.wait_state_change_events.pop()["event"].set()

    async def _notify_session_detached(self) -> None:
        from plex.subscribe import sub_man  # circular import

        await sub_man.notify_device_disconnected(self.dlna)

    async def state_changed(self, changed_state: DotMap) -> None:
        removed_event = []
        for e in self.wait_state_change_events:
            fields = e['interesting_fields']
            matched = not fields
            if not matched:
                matched = any(f in changed_state.keys() for f in fields)
            if not matched and fields and "elapsed_jump" in fields:
                matched = "elapsed" in changed_state and \
                    not (0 <= changed_state.elapsed - changed_state.old.elapsed <= 1000)
            if matched:
                e['event'].set()
                removed_event.append(e)
        for r in removed_event:
            self.wait_state_change_events.remove(r)
        self._update_stats(changed_state)

    async def wait_for_event(self, interesting_fields: list[str] | None = None) -> None:
        """Wait for a state change in ``interesting_fields`` (any field if None).

        Also returns when a newer waiter evicts this one. Bound the wait with
        ``asyncio.timeout()``: cancellation removes the waiter.
        """
        self.state.touch_access_time()
        event = asyncio.Event()
        entry: WaitStateChangeEntry = {"event": event, "interesting_fields": interesting_fields}
        self.wait_state_change_events.append(entry)
        if len(self.wait_state_change_events) > 3:
            # Evict the OLDEST waiter, not the entry we just appended —
            # popping the newest would make every new long-poll return
            # immediately once 3 waiters exist.
            e = self.wait_state_change_events.pop(0)
            e['event'].set()
        try:
            await event.wait()
        finally:
            # Always clean up the entry, whether the event was set or the wait was cancelled
            if entry in self.wait_state_change_events:
                self.wait_state_change_events.remove(entry)

    def _normalize_state(self, value: XmlValue) -> str | None:
        state_value = extract_value(value)
        if isinstance(state_value, str):
            return state_value.upper()
        return None

    def _update_stats(self, changed_state: DotMap) -> None:
        # Skip stat tracking if this device is being controlled by a virtual device
        if self._controlled_by_virtual_device:
            return

        if 'state' not in changed_state.keys():
            return
        now = datetime.now(UTC)
        current_state = self._normalize_state(self.state.state)

        if current_state == "PLAYING" and self.stats_session_start is None:
            self.stats_session_start = now
            self.stats_play_count += 1
            _persist_stats(settings.increment_play_count, self.dlna.uuid)
        elif self.stats_session_start is not None and current_state != "PLAYING":
            elapsed = int((now - self.stats_session_start).total_seconds() * 1000)
            if elapsed > 0:
                self.stats_play_duration_ms += elapsed
                _persist_stats(settings.add_play_duration_ms, self.dlna.uuid, elapsed)
            self.stats_session_start = None
            _persist_stats(settings.mark_device_status, self.dlna.uuid, "online")
        else:
            status = "playing" if current_state == "PLAYING" else "online"
            _persist_stats(settings.mark_device_status, self.dlna.uuid, status)

    def stats_snapshot(self) -> StatsSnapshotDict:
        session_start = self.stats_session_start
        playing = session_start is not None and self._normalize_state(self.state.state) == "PLAYING"
        current_session_ms = 0
        if playing and session_start is not None:
            current_session_ms = int((datetime.now(UTC) - session_start).total_seconds() * 1000)
        status = "playing" if playing else "online"
        return {
            "play_count": self.stats_play_count,
            "play_duration_ms": self.stats_play_duration_ms,
            "current_session_ms": current_session_ms,
            "status": status,
            "ip": self.dlna.ip
        }

    async def play_media(
        self,
        container_key: str,
        key: str | None = None,
        offset: int = 0,
        paused: bool = False,
        query_params: QueryParams | None = None,
    ) -> None:
        self.state.touch_access_time()
        if query_params is not None:
            self.plex_lib.update(query_params)

        controller = self.virtual_controller()
        if controller is not None:
            try:
                controller.suspend_member(self, reason="solo playback request")
                controller_adapter = await adapter_by_device(controller)
                logger.info(
                    "%s releasing from virtual controller %s before solo playback", self.dlna.name, controller.name
                )
                await controller_adapter.stop(force=True)
            except Exception as exc:
                logger.warning("%s failed to stop virtual controller %s: %s", self.dlna.name, controller.name, exc)

        self.state.update(uri=None)
        self.queue = self.plex_lib.get_queue(container_key)
        await self.queue.get_info()
        await self.play_selected_queue_item(offset=offset, paused=paused)

    async def play_selected_queue_item(self, offset: int = 0, paused: bool = False) -> None:
        queue = self.queue
        if queue is None:
            return
        track = await queue.selected_track()

        needs_transcode = not queue.is_track_playable(track)
        if needs_transcode:
            title = getattr(track, 'title', 'Unknown')
            artist = getattr(track, 'grandparentTitle', 'Unknown Artist')
            media = track.Media[0] if hasattr(track, 'Media') and track.Media else None
            bitrate = getattr(media, 'bitrate', 'unknown') if media else 'unknown'
            sample_rate = getattr(media, 'audioSampleRate', 'unknown') if media else 'unknown'
            logger.info("%s high-bitrate track detected: '%s' by %s (%s kbps, %s Hz)",
                        self.dlna.name, title, artist, bitrate, sample_rate)
            logger.info("%s using Plex transcode for Sonos compatibility", self.dlna.name)

        async with self._transport_lock:
            self._transport_cancel_requested = False
            url = queue.url_for_track(track, force_transcode=needs_transcode)
            metadata = queue.metadata_for_track(track, url, force_transcode=needs_transcode)
            operation_id = self._start_transport_operation(url)
            self._active_operation_target_paused = paused
            try:
                self.current_track_info = track
                attempt = 0
                while True:
                    attempt += 1
                    if attempt > 1:
                        logger.debug("%s retrying transport load attempt %d for %s", self.dlna.name, attempt, url)
                        self._reset_active_operation_tracking()
                    await self._issue_transport_commands(
                        url, metadata, offset=offset if attempt == 1 else 0, paused=paused
                    )
                    settled = await self._await_transport_settle(operation_id)
                    if self._transport_cancel_requested:
                        logger.info("%s transport operation %d cancelled by stop", self.dlna.name, operation_id)
                        break
                    if settled or attempt >= self._transport_max_attempts:
                        if not settled:
                            logger.warning(
                                "%s transport load timed out after %d attempts for %s", self.dlna.name, attempt, url
                            )
                        break
            finally:
                self._finish_transport_operation(operation_id)
            self.current_track_info = track

    def _reset_active_operation_tracking(self) -> None:
        if not self._active_operation_id or not self._active_target_uri:
            return
        self._active_operation_event = asyncio.Event()
        self._active_operation_uri_confirmed = False
        self._active_operation_state_ready = False
        self._active_operation_state_confirmed = False
        self._seen_playing_since_operation = False
        self._operation_start_time = time.monotonic()
        self._transport_state_override = {
            "state": "TRANSITIONING",
            "current_uri": self._active_target_uri
        }

    async def _issue_transport_commands(self, url: str, metadata: str = "", *, offset: int, paused: bool) -> None:
        self.state.update(state="TRANSITIONING")
        self.state.check_all_next_loop = True
        if url == self.state.current_uri:
            self.state.update(uri=None)
        else:
            self.state.update(uri=url)
        logger.debug("%s SetAVTransportURI: %s", self.dlna.name, url)
        await self.dlna.SetAVTransportURI({"CurrentURI": url, "CurrentURIMetaData": metadata})
        if offset != 0:
            self.state.update(position=str(timedelta(milliseconds=offset)))
            await self.dlna.Seek(str(timedelta(milliseconds=offset)))
        else:
            self.state.update(position="0")
        if paused:
            await self.pause()
        else:
            # Poll GetCurrentTransportActions until the device reports Play
            # is available (devices that lack the action return immediately).
            wait_ready = getattr(self.dlna, "wait_for_can_play", None)
            if wait_ready is not None:
                await wait_ready(max_wait=2.0)
            else:
                await asyncio.sleep(0.1)
            await self.play()

    async def _await_transport_settle(self, operation_id: int) -> bool:
        if self._active_operation_id != operation_id or self._active_operation_event is None:
            return True
        try:
            await asyncio.wait_for(self._active_operation_event.wait(), timeout=self._transport_settle_timeout)
            logger.debug("%s transport operation %d settled", self.dlna.name, operation_id)
        except TimeoutError:
            logger.debug("%s transport operation %d timed out waiting for settle", self.dlna.name, operation_id)
            return False
        return self._active_operation_state_confirmed and self._active_operation_id == operation_id

    async def refresh_queue(self, playQueueID: int) -> None:
        if self.queue is None:
            return
        await self.queue.refresh_queue(playQueueID)
        while len(self.wait_state_change_events) > 0:
            e = self.wait_state_change_events.pop()
            e['event'].set()

    async def play(self) -> None:
        await self.dlna.Play()
        self.state.check_all_next_loop = True

    async def stop(self, *, force: bool = False) -> None:
        # Guard against stale Plex stop commands during auto-next transition.
        # When a track ends naturally and auto-next fires, there's a race:
        # the subscriber may report STOPPED to Plex before the state updates
        # to TRANSITIONING, causing Plex to send a redundant stop that kills
        # the auto-next playback.
        if not force and self._auto_next_in_flight:
            logger.info("%s ignoring stale stop command during auto-next transition", self.dlna.name)
            return
        controller = self.virtual_controller()
        if controller is not None and not force:
            logger.info("%s stop request rerouted to virtual device %s", self.dlna.name, controller.name)
            await controller.handle_member_stop_request(self)
            return
        # Abort any in-flight transport operation so we don't wait up to
        # ~18s (retries x settle timeout) for the lock while the user's
        # stop appears to hang.
        self._transport_cancel_requested = True
        settle_event = self._active_operation_event
        if settle_event is not None:
            settle_event.set()
        async with self._transport_lock:
            active_id = self._active_operation_id
            if active_id:
                self._finish_transport_operation(active_id)
            self._suppress_auto_next = True
            # Intentional stop: clear post-operation timestamp so false-STOP
            # detection does not misinterpret the resulting STOPPED event
            self._last_operation_finish_time = None
            self._last_finished_target_uri = None
        self.state.update(state="STOPPED", uri=None)
        self.current_track_info = None
        if force:
            self.queue = None
        await self.dlna.Stop()
        self.state.check_all_next_loop = True

    async def pause(self) -> None:
        if self.state.state == "PLAYING":
            await self.dlna.Pause()
        self.state.update(state="PAUSED_PLAYBACK")
        self.state.check_all_next_loop = True

    async def prev(self) -> None:
        if self.state.elapsed <= 5 * 1000:
            await self.next(revert=True)
        else:
            await self.seek(0)

    async def next(self, revert: bool = False) -> None:
        queue = self.queue
        if queue is None:
            return
        direction = -1 if revert else 1
        current_offset = await queue.selected_offset()
        total_count = await queue.total_count()

        if self.shuffle > 0 and await queue.allow_shuffle():
            if math.isinf(total_count):
                await queue.get_info()
                available_count = await queue.available_count()
                if available_count <= 0:
                    await self.stop()
                    return
                start_offset = queue.start_offset or 0
                current_offset = start_offset + random.randrange(available_count)
            else:
                current_offset = random.randrange(int(total_count))
        else:
            current_offset += direction

        start_offset = queue.start_offset
        last_offset = queue.last_offset if queue.last_offset is not None else "unknown"
        logger.debug("%s next diagnostics current=%s last=%s start=%s total=%s direction=%s",
                     self.dlna.name, current_offset, last_offset, start_offset, total_count, direction)

        if current_offset < 0:
            logger.debug(
                "%s next guard stop: offset<0 current=%s start=%s", self.dlna.name, current_offset, start_offset
            )
            self._auto_next_in_flight = False
            await self.stop()
            return
        if not math.isinf(total_count) and current_offset >= total_count:
            logger.debug(
                "%s next guard stop: offset>=total current=%s total=%s", self.dlna.name, current_offset, total_count
            )
            self._auto_next_in_flight = False
            await self.stop()
            return
        self.state.update(state="TRANSITIONING")
        logger.debug("will play position %s of %s", current_offset, total_count)
        await queue.set_selected_offset(current_offset)
        logger.debug("%s next invoking play_selected_queue_item offset=%s", self.dlna.name, current_offset)
        await self.play_selected_queue_item()

    async def skip_to_track(self, key: str) -> None:
        if self.queue is None:
            return
        self.state.update(state="TRANSITIONING")
        await self.queue.select_track_key(key)
        await self.play_selected_queue_item()

    async def seek(self, offset: int) -> None:
        # Update state immediately to reflect the seek position before DLNA device responds
        self.state.update(position=str(timedelta(milliseconds=offset)))
        await self.dlna.Seek(str(timedelta(milliseconds=offset)))
        # Force a state check on next loop to sync with actual DLNA device position
        self.state.check_all_next_loop = True

    async def get_elapsed(self) -> int:
        position_info = await self.dlna.GetPositionInfo()
        if position_info is None:
            return 0
        t = position_info.RelTime
        t = parse_timedelta(t)
        return int(t.total_seconds() * 1000)

    async def get_volume(self) -> int:
        volume = await self.dlna.GetVolume()
        if volume is None:
            return 0
        volume_val = int(volume.CurrentVolume)
        return convert_volume(volume_val, self.dlna.volume_max, self.dlna.volume_min, 100, 0, 1)

    _REQUESTED_VOLUME_GRACE = 5.0

    def _reported_volume(self) -> int | None:
        requested = getattr(self, "_requested_volume", None)
        if requested is None:
            return self.state.volume
        lock = getattr(self, "_volume_lock", None)
        if (lock is not None and lock.locked()) or (
                time.monotonic() < self._requested_volume_until and self.state.volume != requested):
            return requested
        self._requested_volume = None
        return self.state.volume

    async def set_volume(self, volume: int) -> None:
        self._requested_volume = volume
        self._requested_volume_until = time.monotonic() + self._REQUESTED_VOLUME_GRACE
        volume = convert_volume(volume, 100, 0, self.dlna.volume_max, self.dlna.volume_min, self.dlna.volume_step)
        volume_lock = getattr(self, "_volume_lock", None)
        if volume_lock is None:
            volume_lock = asyncio.Lock()
            self._volume_lock = volume_lock
        self._pending_volume = volume
        if volume_lock.locked():
            return
        async with volume_lock:
            try:
                while self._pending_volume is not None:
                    target, self._pending_volume = self._pending_volume, None
                    await self.dlna.SetVolume(target)
            except BaseException:
                self._pending_volume = None
                self._requested_volume = None
                raise
        self._requested_volume_until = time.monotonic() + self._REQUESTED_VOLUME_GRACE
        self.state.check_all_next_loop = True

    async def is_muted(self) -> str | bool | int | None:
        mute = await self.dlna.GetMute()
        if mute is None:
            return None
        return mute.CurrentMute

    def start_plex_tv_notify(self) -> None:
        self._plex_tv_task = asyncio.create_task(
            self._update_plex_tv_connection_loop(),
            name=f"plex_tv_notify_{self.dlna.name}"
        )

    async def _update_plex_tv_connection_loop(self) -> None:
        try:
            while True:
                try:
                    await self.update_plex_tv_connection()
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    logger.warning("Plex TV connection update timed out for %s", self.dlna.name)
                except Exception:
                    logger.exception("Unexpected error updating Plex TV connection")
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.debug("Plex TV connection loop cancelled for %s", self.dlna.name)

    async def update_plex_tv_connection(self) -> None:
        if not settings.host_ip:
            return
        if not self.plex_bind_token:
            self.plex_bind_token = settings.get_token_for_uuid(self.dlna.uuid)
            if not self.plex_bind_token:
                return
        conn = [("Connection[][uri]", f"http://{settings.host_ip}:{settings.http_port}")]
        if settings.extra_connection_host:
            conn.append(("Connection[][uri]", f"http://{settings.extra_connection_host}:{settings.http_port}"))
        await g.http.put(f"https://plex.tv/devices/{self.dlna.uuid}?X-Plex-Token={self.plex_bind_token}",
                         data=conn,
                         headers=pms_header(self.dlna))

    def update_state(self, info: DotMap) -> None:
        if info.propertyset:
            info = info.propertyset.property.LastChange.Event.InstanceID
        else:
            return
        state = info.TransportState['@val']
        uri = info.AVTransportURI['@val']
        pos = info.RelativeTimePosition['@val']
        if not state and not uri and not pos:
            logger.debug("ignoring notice no info")
            return
        if not state:
            state = ""
        if not uri:
            uri = ""
        if not pos:
            pos = ""
        if __debug__:
            logger.debug("%s update state from sub %s %s %s", self.dlna.name, state, uri, pos)
        if state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
            self.state.touch_access_time()
        self.state.update(state=state, uri=uri, position=pos)

    @property
    def is_busy(self) -> bool:
        """True while a Plex session is playing or a transport operation is in flight."""
        if self.queue is None:
            return False
        return (
            self.state.state in ("PLAYING", "TRANSITIONING")
            or bool(self._active_operation_id)
            or self._auto_next_in_flight
        )

    @property
    def plex_state(self) -> str | None:
        if self.state.state is None:
            return None
        if self.state.state == "PLAYING":
            return "playing"
        if self.state.state == "STOPPED":
            return "stopped"
        if self.state.state == "NO_MEDIA_PRESENT":
            return "stopped"
        if self.state.state == "PAUSED_PLAYBACK":
            return "paused"
        if self.state.state == "TRANSITIONING":
            return "playing"
        return None

    async def get_pms_state(self) -> PmsStateDict | None:
        if self.state is None:
            return None
        d = await self.get_state()
        pms_state: PmsStateDict = {"X-Plex-Token": self.plex_lib.token}
        if "state" in d:
            pms_state["state"] = d["state"]
        if "ratingKey" in d:
            pms_state["ratingKey"] = d["ratingKey"]
        if "key" in d:
            pms_state["key"] = d["key"]
        if "time" in d:
            pms_state["time"] = d["time"]
        if "duration" in d:
            pms_state["duration"] = d["duration"]
        if "playQueueItemID" in d:
            pms_state["playQueueItemID"] = d["playQueueItemID"]
        if "shuffle" in d:
            pms_state["shuffle"] = d["shuffle"]
        if "repeat" in d:
            pms_state["repeat"] = d["repeat"]
        if "containerKey" in d:
            pms_state["containerKey"] = d["containerKey"]
        return pms_state

    async def get_state(self) -> AdapterStateDict:
        if self.state is None or self.queue is None:
            return {}
        transitioning = self._transport_state_override is not None or self._auto_next_in_flight
        if not transitioning and self.state.state in ("STOPPED", "NO_MEDIA_PRESENT", None):
            return {}
        lib_info = self.plex_lib.get_info()
        shuffle = self.shuffle
        if shuffle > 0 and not await self.queue.allow_shuffle():
            shuffle = 0
        track_info = await self.queue.get_track_info()
        time = self.state.elapsed
        volume = self._reported_volume()
        mute = "1" if self.state.muted else "0"
        state: AdapterStateDict = {
            'state': self.plex_state,
            'time': time,
            'volume': volume,
            'mute': mute,
            'shuffle': shuffle,
            'repeat': self.queue.repeat,
            'duration': track_info['duration'],
            'key': track_info['key'],
            'ratingKey': track_info['ratingKey'],
            'containerKey': track_info['containerKey'],
            'playQueueID': track_info['playQueueID'],
            'playQueueVersion': track_info['playQueueVersion'],
            'playQueueItemID': track_info['playQueueItemID'],
            'title': track_info['title'],
            'artist': track_info['artist'],
            'album': track_info['album'],
            'thumb': track_info['thumb'],
            'art': track_info['art'],
            'grandparentThumb': track_info['grandparentThumb'],
            'parentThumb': track_info['parentThumb'],
            'protocol': lib_info['protocol'],
            'address': lib_info['address'],
            'port': lib_info['port'],
            'machineIdentifier': lib_info['machineIdentifier'],
        }
        if self._transport_state_override:
            state['state'] = 'paused' if self._active_operation_target_paused else 'playing'
            state['time'] = 0
        elif self._auto_next_in_flight and state['state'] in ("stopped", None):
            state['state'] = 'playing'
            state['time'] = 0
        return state

    def __del__(self) -> None:
        state = getattr(self, "state", None)
        if state is not None:
            state._thread_should_stop = True
