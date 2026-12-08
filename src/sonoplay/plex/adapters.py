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
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import html
import logging
import math
import random
from threading import current_thread
import time
from typing import TYPE_CHECKING, Optional, TypedDict
import weakref

from starlette.datastructures import QueryParams

from sonoplay.core.http import http_session
from sonoplay.core.tasks import spawn
from sonoplay.dlna.device_events import announce_device_disconnected
from sonoplay.dlna.quirks import get_device_quirks
from sonoplay.dlna.renderer_replies import TransportChangeEvent
from sonoplay.dlna.transport_state import TransportState
from sonoplay.dlna.volume import convert_volume
from sonoplay.dlna.xml import XmlValue, extract_value
from sonoplay.plex.dlna_state import DlnaState
from sonoplay.plex.headers import pms_header
from sonoplay.plex.models import PlexTrack
from sonoplay.plex.play_queue import PlayQueue
from sonoplay.plex.play_state import PlexPlayState
from sonoplay.plex.plex_lib import PlexLib
from sonoplay.plex.state_change import StateChange, StateChangeWaiter, StateField
from sonoplay.settings import settings
from sonoplay.settings.datastore import DeviceStatus

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from sonoplay.dlna.dlna_device import DlnaDevice
    from sonoplay.dlna.virtual.devices import VirtualDlnaDevice


@dataclass(frozen=True)
class TransportStateOverride:
    state: TransportState
    current_uri: str | None


@dataclass(frozen=True)
class TransportOperationSnapshot:
    in_progress: bool
    state_confirmed: bool
    target_paused: bool
    override: TransportStateOverride | None


class StatsSnapshotDict(TypedDict):
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    status: DeviceStatus
    ip: str


class AdapterStateDict(TypedDict, total=False):
    state: PlexPlayState | None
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
        "state": PlexPlayState | None,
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


adapters: dict[str, "PlexDlnaAdapter"] = {}
_adapters_lock = asyncio.Lock()

_stats_io_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stats-io")


def _log_stats_persistence_failure[R](future: Future[R]) -> None:
    exc = future.exception()
    if exc is not None:
        logger.error("persisting device stats failed", exc_info=exc)


def _persist_stats[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> None:
    _stats_io_executor.submit(fn, *args, **kwargs).add_done_callback(_log_stats_persistence_failure)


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
        if adapters.get(adapter.dlna.uuid) is not adapter:
            return
        del adapters[adapter.dlna.uuid]
    plex_tv_task = adapter._plex_tv_task
    if plex_tv_task is not None and not plex_tv_task.done():
        plex_tv_task.cancel()
    adapter.queue = None
    await adapter.state.close()


def _comparable_uri_undoing_heos_html_escaping(uri: str | None) -> str:
    if not uri:
        return ""
    return html.unescape(uri).strip()


_LOADED_TRANSPORT_STATES = (TransportState.PLAYING, TransportState.PAUSED_PLAYBACK)


def _reports_stopped(changed_state: StateChange) -> bool:
    return changed_state.new_state == TransportState.STOPPED


def _is_playing_to_stopped(changed_state: StateChange) -> bool:
    return _reports_stopped(changed_state) and changed_state.old_state == TransportState.PLAYING


def _transition_ended_without_playing(changed: StateChange) -> bool:
    return bool(
        changed.new_state
        and changed.new_state != TransportState.PLAYING
        and changed.old_state == TransportState.TRANSITIONING
    )


def _stopped_on_its_own_despite_sonos_elapsed_reset(changed: StateChange) -> bool:
    return (
        not changed.new_uri
        and changed.old_state == TransportState.PLAYING
        and changed.new_state == TransportState.STOPPED
    )


class PlexDlnaAdapter:
    PREMATURE_STOPPED_KNOWN_ISSUES = "LMS-uPnP #63, go2tv #43"
    PREMATURE_STOPPED_ACCEPTED_AFTER_SECONDS = 10.0
    FALSE_STOP_TRACK_EDGE_MS = 5000
    TRACK_END_TOLERANCE_MS = 2000
    MAX_STATE_WAITERS = 3
    CAN_PLAY_MAX_WAIT_SECONDS = 2.0
    PLAYING_AFTER_LOAD_MAX_WAIT_SECONDS = 10.0
    PLAYING_AFTER_LOAD_POLL_SECONDS = 0.1
    RESUME_OFFSET_TOLERANCE_MS = 2000
    PAUSE_RETRY_SECONDS = 2.0
    PREV_RESTARTS_TRACK_AFTER_MS = 5000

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
        self.wait_state_change_events: list[StateChangeWaiter] = []
        self.current_track_info: PlexTrack | None = None
        stored_stats = settings.get_device_stats(self.dlna.uuid)
        self.stats_play_count: int = stored_stats["play_count"]
        self.stats_play_duration_ms: int = stored_stats["play_duration_ms"]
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
        self._user_resumed_during_load = False
        self._user_seeked_during_load = False
        self._pause_once_loaded = False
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
        self.state.start_looping()

    async def _with_no_notice(self, coro: Awaitable[None]) -> None:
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
        self._transport_state_override = TransportStateOverride(TransportState.TRANSITIONING, target_uri)
        self._suppress_auto_next = False
        self._reset_premature_stopped_tracking()
        logger.debug("%s transport operation %d started for %s", self.dlna.name, self._active_operation_id, target_uri)
        return self._active_operation_id

    def _finish_transport_operation(self, operation_id: int) -> None:
        if self._active_operation_id != operation_id:
            return
        logger.debug("%s transport operation %d finished", self.dlna.name, operation_id)
        self._remember_finished_operation_for_false_stop_protection()
        self._clear_active_operation()

    def _reset_premature_stopped_tracking(self) -> None:
        self._seen_playing_since_operation = False
        self._operation_start_time = time.monotonic()

    def _remember_finished_operation_for_false_stop_protection(self) -> None:
        self._last_operation_finish_time = time.monotonic()
        self._last_finished_target_uri = self._active_target_uri

    def _forget_finished_operation_for_false_stop_protection(self) -> None:
        self._last_operation_finish_time = None
        self._last_finished_target_uri = None

    def _clear_active_operation(self) -> None:
        self._active_operation_id = 0
        self._active_target_uri = None
        self._active_operation_event = None
        self._active_operation_uri_confirmed = False
        self._active_operation_state_ready = False
        self._active_operation_state_confirmed = False
        self._active_operation_target_paused = False
        self._transport_state_override = None

    def _should_ignore_premature_stopped(self, changed_state: StateChange) -> bool:
        if self._active_operation_id == 0:
            return False
        if not _reports_stopped(changed_state):
            return False
        if not self._device_may_stop_between_set_uri_and_play():
            return False
        stopped_after_playing_is_genuine = self._seen_playing_since_operation
        if stopped_after_playing_is_genuine:
            return False
        if self._premature_stopped_grace_expired():
            return False
        logger.debug(
            "%s ignoring premature STOPPED (no PLAYING seen yet; %s)",
            self.dlna.name,
            self.PREMATURE_STOPPED_KNOWN_ISSUES,
        )
        return True

    def _device_may_stop_between_set_uri_and_play(self) -> bool:
        quirks = get_device_quirks(self.dlna)
        return quirks.get("ignore_premature_stopped", True)

    def _premature_stopped_grace_expired(self) -> bool:
        if not self._operation_start_time:
            return False
        elapsed = time.monotonic() - self._operation_start_time
        if elapsed > self.PREMATURE_STOPPED_ACCEPTED_AFTER_SECONDS:
            logger.debug("%s accepting STOPPED after %.1fs timeout", self.dlna.name, elapsed)
            return True
        return False

    def _check_post_operation_false_stop(self, changed_state: StateChange) -> bool:
        if self._in_false_stop_recovery:
            return False
        if not _is_playing_to_stopped(changed_state):
            return False
        if self._last_operation_finish_time is None:
            return False

        time_since_finish = time.monotonic() - self._last_operation_finish_time
        if time_since_finish > self._post_operation_protection_window:
            return False

        elapsed = self.state.elapsed or 0
        duration = self.state.current_track_duration or 0
        if self._is_mid_track(elapsed, duration):
            return False

        logger.info(
            "%s detected false STOP %.2fs after transport operation (elapsed=%dms, duration=%dms), triggering recovery",
            self.dlna.name,
            time_since_finish,
            elapsed,
            duration,
        )
        self._replay_after_sonos_false_stop()
        return True

    def _is_mid_track(self, elapsed: int, duration: int) -> bool:
        edge = self.FALSE_STOP_TRACK_EDGE_MS
        return elapsed > edge and duration > 0 and (duration - elapsed) > edge

    def _replay_after_sonos_false_stop(self) -> None:
        self._last_operation_finish_time = None
        self._suppress_auto_next = True
        self._in_false_stop_recovery = True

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

        spawn(recover_playback(), name=f"recover playback {self.dlna.name}")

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

    @property
    def is_changing_track(self) -> bool:
        return self._transport_state_override is not None or self._auto_next_in_flight

    @property
    def is_controlled_by_virtual_device(self) -> bool:
        return self._controlled_by_virtual_device

    def transport_operation(self) -> TransportOperationSnapshot:
        return TransportOperationSnapshot(
            in_progress=bool(self._active_operation_id) or self._active_operation_state_ready,
            state_confirmed=self._active_operation_state_confirmed,
            target_paused=self._active_operation_target_paused,
            override=self._transport_state_override,
        )

    def virtual_controller(self) -> Optional["VirtualDlnaDevice"]:
        if self._virtual_controller_ref is None:
            return None
        return self._virtual_controller_ref()

    def check_auto_next(self, changed: StateChange) -> bool:
        if self._auto_next_is_blocked():
            return False
        queue = self.queue
        if queue is None:
            return False
        if _transition_ended_without_playing(changed):
            return False

        async def auto_next() -> None:
            if queue.repeat == 1:
                await self.play_selected_queue_item()
            elif (
                queue.repeat == 2
                and (await queue.selected_offset()) >= (await queue.total_count() - 1)
                and self.shuffle == 0
            ):
                await queue.set_selected_offset(0)
                await self.play_selected_queue_item()
            else:
                await self.next()

        if (
            self.state.current_uri is not None
            and not changed.new_state
            and not changed.new_uri
            and self.current_track_info
            and self.current_track_info.duration is not None
        ):
            if self._elapsed_reached_track_end(changed, self.current_track_info.duration):
                logger.info(
                    "auto next stopped %s, elapsed: %s -> %s, %s",
                    self.state.state,
                    changed.elapsed.old if changed.elapsed else None,
                    changed.elapsed.new if changed.elapsed else None,
                    self.current_track_info.duration,
                )
                self._launch_auto_next(auto_next())
                return True
        elif _stopped_on_its_own_despite_sonos_elapsed_reset(changed):
            logger.info(
                "auto next transitioning %s %s (elapsed=%s duration=%s)",
                changed.old_state,
                changed.new_state,
                self.state.elapsed,
                self.state.current_track_duration,
            )
            self._launch_auto_next(auto_next())
            return True
        return False

    def _auto_next_is_blocked(self) -> bool:
        virtual_device_orchestrates_playback = self._controlled_by_virtual_device
        return (
            virtual_device_orchestrates_playback
            or self._suppress_auto_next
            or self._auto_next_in_flight
            or bool(self._active_operation_id)
        )

    def _elapsed_reached_track_end(self, changed: StateChange, duration: int) -> bool:
        if changed.elapsed is None:
            return False
        old_elapsed, new_elapsed = changed.elapsed.old, changed.elapsed.new
        elapsed_wrapped_to_zero_near_end = (
            new_elapsed == 0 < old_elapsed <= duration and duration - old_elapsed <= self.TRACK_END_TOLERANCE_MS
        )
        if elapsed_wrapped_to_zero_near_end:
            return True
        elapsed_entered_last_whole_second = bool(
            new_elapsed and new_elapsed > old_elapsed and duration // 1000 * 1000 <= new_elapsed <= duration
        )
        return elapsed_entered_last_whole_second

    def _launch_auto_next(self, auto_next: Awaitable[None]) -> None:
        self._hide_stop_from_plex_before_scheduling_auto_next()
        spawn(self._with_no_notice(auto_next), name=f"auto next {self.dlna.name}")

    def _hide_stop_from_plex_before_scheduling_auto_next(self) -> None:
        self.no_notice = True
        self._auto_next_in_flight = True
        self.state.update(state=TransportState.TRANSITIONING, uri=None)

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
        changed_state: StateChange,
        *,
        polled_transport: tuple[str, str] | None = None,
    ) -> None:
        if self.loop.is_closed():
            return
        try:
            on_adapter_loop = asyncio.get_running_loop() is self.loop
        except RuntimeError:
            on_adapter_loop = False
        if on_adapter_loop:
            self._on_state_change(changed_state, polled_transport)
        else:
            self.loop.call_soon_threadsafe(self._on_state_change, changed_state, polled_transport)

    def _on_state_change(self, changed_state: StateChange, polled_transport: tuple[str, str] | None) -> None:
        if changed_state and (__debug__ or not changed_state.is_only_a_regular_elapsed_tick):
            logger.debug("%s state change notified %s", self.dlna.name, changed_state)

        reported_uri, reported_state = polled_transport or (changed_state.new_uri, changed_state.new_state)
        playing_other_uri = self._reports_previous_uri_during_operation(reported_uri, reported_state)
        if playing_other_uri:
            self._active_operation_state_ready = False
            logger.debug(
                "%s ignoring %s for previous URI during transport operation %d",
                self.dlna.name,
                reported_state,
                self._active_operation_id,
            )
        elif reported_state == TransportState.PLAYING:
            self._seen_playing_since_operation = True

        if self._should_ignore_premature_stopped(changed_state):
            self._confirm_target_uri_arriving_with_premature_stopped(changed_state)
            self.state.update(state=TransportState.TRANSITIONING)
            return

        if self._active_operation_id:
            if self._track_target_uri_during_operation(changed_state, reported_uri):
                return
            if self._track_target_state_during_operation(changed_state, reported_state, playing_other_uri):
                return
        if self._is_external_takeover(reported_uri):
            self._detach_for_external_takeover()
            return
        if not changed_state:
            return
        if self._check_post_operation_false_stop(changed_state):
            return
        n = self.check_auto_next(changed_state)
        if not n:
            spawn(self.state_changed(changed_state), name=f"state changed {self.dlna.name}")

    def _reports_previous_uri_during_operation(self, reported_uri: str | None, reported_state: str | None) -> bool:
        return bool(
            self._active_operation_id
            and reported_state in _LOADED_TRANSPORT_STATES
            and reported_uri
            and reported_uri != self._active_target_uri
        )

    def _confirm_target_uri_arriving_with_premature_stopped(self, changed_state: StateChange) -> None:
        if self._active_operation_id and changed_state.new_uri == self._active_target_uri:
            self._active_operation_uri_confirmed = True

    def _confirm_active_operation(self, confirmed_by: str) -> None:
        self._active_operation_state_confirmed = True
        self._set_active_operation_event()
        logger.debug("%s transport operation %d %s confirmed", self.dlna.name, self._active_operation_id, confirmed_by)
        self._transport_state_override = None

    def _track_target_uri_during_operation(self, changed_state: StateChange, reported_uri: str | None) -> bool:
        if reported_uri and reported_uri == self._active_target_uri:
            self._active_operation_uri_confirmed = True
            if self._active_operation_state_ready and not self._active_operation_state_confirmed:
                self._confirm_active_operation("uri")
            return False
        if changed_state.current_uri is None:
            return False
        if changed_state.new_uri is None and self._uri_left_active_target(changed_state):
            logger.debug("%s ignoring transient URI clear during active transport operation", self.dlna.name)
            self.state.update(uri=self._active_target_uri)
            return True
        if changed_state.new_uri and changed_state.new_uri != self._active_target_uri:
            if self._uri_left_active_target(changed_state):
                self._handle_uri_reversion_from_target(changed_state)
                return True
            if __debug__:
                logger.debug(
                    "%s received uri %s while targeting %s",
                    self.dlna.name,
                    changed_state.new_uri,
                    self._active_target_uri,
                )
        return False

    def _uri_left_active_target(self, changed_state: StateChange) -> bool:
        return changed_state.old_uri == self._active_target_uri

    def _handle_uri_reversion_from_target(self, changed_state: StateChange) -> None:
        device_rejected_confirmed_target = self._active_operation_uri_confirmed
        if device_rejected_confirmed_target:
            if self._rejected_track_was_already_transcoded():
                self._skip_track_rejected_after_transcode()
                return
        else:
            logger.debug("%s ignoring phantom URI reversion (device never confirmed target)", self.dlna.name)
        logger.debug(
            "%s reverting URI %s -> restoring target %s",
            self.dlna.name,
            changed_state.new_uri,
            self._active_target_uri,
        )
        self.state.update(uri=self._active_target_uri)

    def _rejected_track_was_already_transcoded(self) -> bool:
        track_info = self.current_track_info
        if self.queue is None or not track_info:
            return False
        return not self.queue.is_track_playable(track_info)

    def _skip_track_rejected_after_transcode(self) -> None:
        logger.warning(
            "%s device rejected track even after transcode attempt, skipping to next",
            self.dlna.name,
        )
        self._abort_transport_operation_instead_of_waiting_for_its_retries()
        spawn(self.next(), name=f"skip rejected track {self.dlna.name}")

    def _track_target_state_during_operation(
        self,
        changed_state: StateChange,
        reported_state: str | None,
        playing_other_uri: bool,
    ) -> bool:
        if not playing_other_uri and reported_state in _LOADED_TRANSPORT_STATES:
            self._active_operation_state_ready = True
            if self._active_operation_uri_confirmed and not self._active_operation_state_confirmed:
                self._confirm_active_operation("state")
            return False
        if changed_state.new_state == TransportState.STOPPED and not self._active_operation_state_confirmed:
            logger.debug("%s ignoring STOP during active transport operation", self.dlna.name)
            self.state.update(state=TransportState.TRANSITIONING)
            return True
        return False

    def _is_external_takeover(self, reported_uri: str | None) -> bool:
        if (
            self._active_operation_id
            or self._auto_next_in_flight
            or self._in_false_stop_recovery
            or self._controlled_by_virtual_device
            or self.queue is None
            or not self._last_finished_target_uri
        ):
            return False
        reported = _comparable_uri_undoing_heos_html_escaping(reported_uri)
        return bool(reported) and reported != _comparable_uri_undoing_heos_html_escaping(self._last_finished_target_uri)

    def _detach_for_external_takeover(self) -> None:
        logger.info("%s external playback detected, detaching Plex session", self.dlna.name)
        self.queue = None
        self.current_track_info = None
        self._forget_finished_operation_for_false_stop_protection()
        self._suppress_auto_next = True
        self._release_state_waiters()
        spawn(self._notify_session_detached(), name=f"session detached {self.dlna.name}")

    def _release_state_waiters(self) -> None:
        while self.wait_state_change_events:
            self.wait_state_change_events.pop().event.set()

    async def _notify_session_detached(self) -> None:
        await announce_device_disconnected(self.dlna)

    async def state_changed(self, changed_state: StateChange) -> None:
        woken = [waiter for waiter in self.wait_state_change_events if waiter.is_woken_by(changed_state)]
        for waiter in woken:
            waiter.event.set()
            self.wait_state_change_events.remove(waiter)
        self._update_stats(changed_state)

    async def wait_for_event(self, fields: frozenset[StateField] = frozenset()) -> None:
        self.state.touch_access_time()
        event = asyncio.Event()
        entry = StateChangeWaiter(event=event, fields=fields)
        self.wait_state_change_events.append(entry)
        if len(self.wait_state_change_events) > self.MAX_STATE_WAITERS:
            self._release_oldest_state_waiter()
        try:
            await event.wait()
        finally:
            if entry in self.wait_state_change_events:
                self.wait_state_change_events.remove(entry)

    def _release_oldest_state_waiter(self) -> None:
        self.wait_state_change_events.pop(0).event.set()

    def _normalize_state(self, value: XmlValue) -> str | None:
        state_value = extract_value(value)
        if isinstance(state_value, str):
            return state_value.upper()
        return None

    def _update_stats(self, changed_state: StateChange) -> None:
        if self._controlled_by_virtual_device:
            return
        if changed_state.state is None:
            return
        now = datetime.now(UTC)
        current_state = self._normalize_state(self.state.state)

        if current_state == TransportState.PLAYING and self.stats_session_start is None:
            self.stats_session_start = now
            self.stats_play_count += 1
            _persist_stats(settings.increment_play_count, self.dlna.uuid)
        elif self.stats_session_start is not None and current_state != TransportState.PLAYING:
            elapsed = int((now - self.stats_session_start).total_seconds() * 1000)
            if elapsed > 0:
                self.stats_play_duration_ms += elapsed
                _persist_stats(settings.add_play_duration_ms, self.dlna.uuid, elapsed)
            self.stats_session_start = None
            _persist_stats(settings.mark_device_status, self.dlna.uuid, DeviceStatus.ONLINE)
        else:
            status = DeviceStatus.PLAYING if current_state == TransportState.PLAYING else DeviceStatus.ONLINE
            _persist_stats(settings.mark_device_status, self.dlna.uuid, status)

    def stats_snapshot(self) -> StatsSnapshotDict:
        session_start = self.stats_session_start
        playing = session_start is not None and self._normalize_state(self.state.state) == TransportState.PLAYING
        current_session_ms = 0
        if playing and session_start is not None:
            current_session_ms = int((datetime.now(UTC) - session_start).total_seconds() * 1000)
        status = DeviceStatus.PLAYING if playing else DeviceStatus.ONLINE
        return {
            "play_count": self.stats_play_count,
            "play_duration_ms": self.stats_play_duration_ms,
            "current_session_ms": current_session_ms,
            "status": status,
            "ip": self.dlna.ip,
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
        await self.queue.ensure_loaded()
        await self.play_selected_queue_item(offset=offset, paused=paused)

    async def play_selected_queue_item(self, offset: int = 0, paused: bool = False) -> None:
        queue = self.queue
        if queue is None:
            return
        track = await queue.selected_track()

        needs_transcode = not queue.is_track_playable(track)
        if needs_transcode:
            title = track.title or "Unknown"
            artist = track.artist or "Unknown Artist"
            media = track.first_media
            bitrate = media.bitrate if media and media.bitrate else "unknown"
            sample_rate = media.audio_sample_rate if media and media.audio_sample_rate else "unknown"
            logger.info(
                "%s high-bitrate track detected: '%s' by %s (%s kbps, %s Hz)",
                self.dlna.name,
                title,
                artist,
                bitrate,
                sample_rate,
            )
            logger.info("%s using Plex transcode for Sonos compatibility", self.dlna.name)

        async with self._transport_lock:
            self._transport_cancel_requested = False
            self._pause_once_loaded = False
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
                    loaded = await self._issue_transport_commands(url, metadata, offset=offset, paused=paused)
                    if not loaded:
                        break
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
                if self._pause_once_loaded and not paused and not self._transport_cancel_requested:
                    await self._try_while_loading("Pause", self.dlna.pause())
            finally:
                self._pause_once_loaded = False
                self._finish_transport_operation(operation_id)
            self.current_track_info = track

    def _reset_active_operation_tracking(self) -> None:
        if not self._active_operation_id or not self._active_target_uri:
            return
        self._active_operation_event = asyncio.Event()
        self._active_operation_uri_confirmed = False
        self._active_operation_state_ready = False
        self._active_operation_state_confirmed = False
        self._reset_premature_stopped_tracking()
        self._transport_state_override = TransportStateOverride(TransportState.TRANSITIONING, self._active_target_uri)

    async def _issue_transport_commands(self, url: str, metadata: str = "", *, offset: int, paused: bool) -> bool:
        self.state.update(state=TransportState.TRANSITIONING)
        self.state.check_all_next_loop = True
        if url == self.state.current_uri:
            self.state.update(uri=None)
        else:
            self.state.update(uri=url)
        logger.debug("%s SetAVTransportURI: %s", self.dlna.name, url)
        await self.dlna.set_av_transport_uri(url, metadata)
        if offset != 0:
            self.state.update(position=str(timedelta(milliseconds=offset)))
            await self.dlna.seek(str(timedelta(milliseconds=offset)))
        else:
            self.state.update(position="0")
        await self._wait_until_device_allows_play()
        self._user_resumed_during_load = False
        self._user_seeked_during_load = False
        await self.dlna.play()
        self.state.check_all_next_loop = True
        if not paused and offset == 0:
            return True
        return await self._settle_loaded_track(offset=offset, paused=paused)

    async def _wait_until_device_allows_play(self) -> None:
        await self.dlna.wait_for_can_play(max_wait=self.CAN_PLAY_MAX_WAIT_SECONDS)

    def _load_was_interrupted(self) -> bool:
        return self._transport_cancel_requested or self._user_resumed_during_load

    async def _settle_loaded_track(self, *, offset: int, paused: bool) -> bool:
        target_state = TransportState.PAUSED_PLAYBACK if paused else TransportState.PLAYING
        deadline = time.monotonic() + self.PLAYING_AFTER_LOAD_MAX_WAIT_SECONDS
        offset_restored = offset == 0
        next_pause_at = 0.0
        while time.monotonic() < deadline and not self._load_was_interrupted():
            info = await self._try_while_loading("GetTransportInfo", self.dlna.get_renderer_transport_info())
            state = info.state if info is not None else None
            if state in _LOADED_TRANSPORT_STATES and not (offset_restored or self._user_seeked_during_load):
                offset_restored = True
                await self._seek_again_if_play_restarted_track(offset)
            if state == target_state:
                self.state.update(state=target_state)
                self.state.check_all_next_loop = True
                return True
            if (
                state == TransportState.PLAYING
                and time.monotonic() >= next_pause_at
                and not self._load_was_interrupted()
            ):
                next_pause_at = time.monotonic() + self.PAUSE_RETRY_SECONDS
                await self._try_while_loading("Pause", self.dlna.pause())
            await asyncio.sleep(self.PLAYING_AFTER_LOAD_POLL_SECONDS)
        if self._load_was_interrupted():
            return True
        logger.warning(
            "%s did not settle on the loaded track within %.0fs",
            self.dlna.name,
            self.PLAYING_AFTER_LOAD_MAX_WAIT_SECONDS,
        )
        if paused:
            await self._try_while_loading("Stop", self.dlna.stop())
        return not paused

    async def _try_while_loading[T](self, name: str, command: Awaitable[T]) -> T | None:
        try:
            return await command
        except Exception as e:
            logger.warning("%s %s failed while loading: %s", self.dlna.name, name, e)
            return None

    async def _seek_again_if_play_restarted_track(self, offset: int) -> None:
        info = await self._try_while_loading("GetPositionInfo", self.dlna.get_position_info())
        if info is not None and info.elapsed.total_seconds() * 1000 >= offset - self.RESUME_OFFSET_TOLERANCE_MS:
            return
        target = str(timedelta(milliseconds=offset))
        logger.debug("%s play restarted the track, seeking again to %s", self.dlna.name, target)
        await self._try_while_loading("Seek", self.dlna.seek(target))
        self.state.update(position=target)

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
            self.wait_state_change_events.pop().event.set()

    async def play(self) -> None:
        self._user_resumed_during_load = True
        self._pause_once_loaded = False
        self._active_operation_target_paused = False
        await self.dlna.play()
        self.state.check_all_next_loop = True

    async def stop(self, *, force: bool = False) -> None:
        stale_plex_stop_racing_auto_next = not force and self._auto_next_in_flight
        if stale_plex_stop_racing_auto_next:
            logger.info("%s ignoring stale stop command during auto-next transition", self.dlna.name)
            return
        controller = self.virtual_controller()
        if controller is not None and not force:
            logger.info("%s stop request rerouted to virtual device %s", self.dlna.name, controller.name)
            await controller.handle_member_stop_request(self)
            return
        self._abort_transport_operation_instead_of_waiting_for_its_retries()
        async with self._transport_lock:
            active_id = self._active_operation_id
            if active_id:
                self._finish_transport_operation(active_id)
            self._suppress_auto_next = True
            self._forget_finished_operation_for_false_stop_protection()
        self.state.update(state=TransportState.STOPPED, uri=None)
        self.current_track_info = None
        if force:
            self.queue = None
        await self.dlna.stop()
        self.state.check_all_next_loop = True

    def _abort_transport_operation_instead_of_waiting_for_its_retries(self) -> None:
        self._transport_cancel_requested = True
        settle_event = self._active_operation_event
        if settle_event is not None:
            settle_event.set()

    async def pause(self) -> None:
        if self._active_operation_id:
            self._active_operation_target_paused = True
            self._pause_once_loaded = True
        elif self.state.state == TransportState.PLAYING:
            await self.dlna.pause()
        self.state.update(state=TransportState.PAUSED_PLAYBACK)
        self.state.check_all_next_loop = True

    async def prev(self) -> None:
        on_first_track = self.queue is not None and await self.queue.selected_offset() == 0
        if self.state.elapsed > self.PREV_RESTARTS_TRACK_AFTER_MS or on_first_track:
            await self.seek(0)
            return
        await self.next(revert=True)

    async def next(self, revert: bool = False) -> None:
        queue = self.queue
        if queue is None:
            return
        direction = -1 if revert else 1
        current_offset = await queue.selected_offset()
        total_count = await queue.total_count()

        if self.shuffle > 0 and await queue.allow_shuffle():
            if math.isinf(total_count):
                await queue.ensure_loaded()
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
        logger.debug(
            "%s next diagnostics current=%s last=%s start=%s total=%s direction=%s",
            self.dlna.name,
            current_offset,
            last_offset,
            start_offset,
            total_count,
            direction,
        )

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
        self.state.update(state=TransportState.TRANSITIONING)
        logger.debug("will play position %s of %s", current_offset, total_count)
        await queue.set_selected_offset(current_offset)
        logger.debug("%s next invoking play_selected_queue_item offset=%s", self.dlna.name, current_offset)
        await self.play_selected_queue_item()

    async def skip_to_track(self, key: str) -> None:
        if self.queue is None:
            return
        if not await self.queue.select_track_key(key):
            logger.warning("%s skipTo %s: track not in the loaded play queue", self.dlna.name, key)
            return
        self.state.update(state=TransportState.TRANSITIONING)
        await self.play_selected_queue_item()

    async def seek(self, offset: int) -> None:
        self._user_seeked_during_load = True
        self.state.update(position=str(timedelta(milliseconds=offset)))
        await self.dlna.seek(str(timedelta(milliseconds=offset)))
        self.state.check_all_next_loop = True

    _REQUESTED_VOLUME_GRACE = 5.0

    def _reported_volume(self) -> int | None:
        requested = self._requested_volume
        if requested is None:
            return self.state.volume
        lock = self._volume_lock
        if (lock is not None and lock.locked()) or (
            time.monotonic() < self._requested_volume_until and self.state.volume != requested
        ):
            return requested
        self._requested_volume = None
        return self.state.volume

    async def set_volume(self, volume: int) -> None:
        self._requested_volume = volume
        self._requested_volume_until = time.monotonic() + self._REQUESTED_VOLUME_GRACE
        volume = convert_volume(volume, 100, 0, self.dlna.volume_max, self.dlna.volume_min, self.dlna.volume_step)
        volume_lock = self._volume_lock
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
                    await self.dlna.set_volume(target)
            except BaseException:
                self._pending_volume = None
                self._requested_volume = None
                raise
        self._requested_volume_until = time.monotonic() + self._REQUESTED_VOLUME_GRACE
        self.state.check_all_next_loop = True

    def start_plex_tv_notify(self) -> None:
        self._plex_tv_task = asyncio.create_task(
            self._update_plex_tv_connection_loop(), name=f"plex_tv_notify_{self.dlna.name}"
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
        hosts = dict.fromkeys(host for host in (settings.host_ip, settings.extra_connection_host) if host)
        conn = [("Connection[][uri]", f"http://{host}:{settings.http_port}") for host in hosts]
        async with http_session().put(
            f"https://plex.tv/devices/{self.dlna.uuid}?X-Plex-Token={self.plex_bind_token}",
            data=conn,
            headers=pms_header(self.dlna),
        ) as response:
            if not response.ok:
                logger.warning("plex.tv rejected connection update for %s: HTTP %s", self.dlna.name, response.status)

    def update_state(self, event: TransportChangeEvent) -> None:
        if event.is_empty:
            logger.debug("ignoring notice no info")
            return
        state, uri, pos = event.state, event.uri, event.position
        if __debug__:
            logger.debug("%s update state from sub %s %s %s", self.dlna.name, state, uri, pos)
        if state in (TransportState.PLAYING, TransportState.TRANSITIONING, TransportState.PAUSED_PLAYBACK):
            self.state.touch_access_time()
        self.state.update(state=state, uri=uri, position=pos)

    @property
    def is_busy(self) -> bool:
        if self.queue is None:
            return False
        return (
            self.state.state in (TransportState.PLAYING, TransportState.TRANSITIONING)
            or bool(self._active_operation_id)
            or self._auto_next_in_flight
        )

    @property
    def plex_state(self) -> PlexPlayState | None:
        if self.state.state is None:
            return None
        if self.state.state == TransportState.PLAYING:
            return PlexPlayState.PLAYING
        if self.state.state == TransportState.STOPPED:
            return PlexPlayState.STOPPED
        if self.state.state == TransportState.NO_MEDIA_PRESENT:
            return PlexPlayState.STOPPED
        if self.state.state == TransportState.PAUSED_PLAYBACK:
            return PlexPlayState.PAUSED
        if self.state.state == TransportState.TRANSITIONING:
            return PlexPlayState.PLAYING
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
        transitioning = self.is_changing_track
        if not transitioning and self.state.state in (TransportState.STOPPED, TransportState.NO_MEDIA_PRESENT, None):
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
            "state": self.plex_state,
            "time": time,
            "volume": volume,
            "mute": mute,
            "shuffle": shuffle,
            "repeat": self.queue.repeat,
            "duration": track_info["duration"],
            "key": track_info["key"],
            "ratingKey": track_info["ratingKey"],
            "containerKey": track_info["containerKey"],
            "playQueueID": track_info["playQueueID"],
            "playQueueVersion": track_info["playQueueVersion"],
            "playQueueItemID": track_info["playQueueItemID"],
            "title": track_info["title"],
            "artist": track_info["artist"],
            "album": track_info["album"],
            "thumb": track_info["thumb"],
            "art": track_info["art"],
            "grandparentThumb": track_info["grandparentThumb"],
            "parentThumb": track_info["parentThumb"],
            "protocol": lib_info["protocol"],
            "address": lib_info["address"],
            "port": lib_info["port"],
            "machineIdentifier": lib_info["machineIdentifier"],
        }
        if self._transport_state_override:
            state["state"] = PlexPlayState.PAUSED if self._active_operation_target_paused else PlexPlayState.PLAYING
            state["time"] = 0
        elif self._auto_next_in_flight and state["state"] in (PlexPlayState.STOPPED, None):
            state["state"] = PlexPlayState.PLAYING
            state["time"] = 0
        return state
