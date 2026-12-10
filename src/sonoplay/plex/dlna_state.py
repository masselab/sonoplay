from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
from threading import Thread, current_thread
from typing import TYPE_CHECKING, Protocol

import aiohttp

from sonoplay.core.ids import TrackUri
from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo
from sonoplay.dlna.transport_state import TransportState
from sonoplay.dlna.volume import convert_volume
from sonoplay.plex.state_change import PolledTransport, RendererSnapshot, StateChange, StateUpdate
from sonoplay.settings import settings

if TYPE_CHECKING:
    from sonoplay.plex.adapters import PlexDlnaAdapter

logger = logging.getLogger(__name__)


class StateChangeCallback(Protocol):
    def __call__(
        self,
        changed_state: StateChange,
        *,
        polled_transport: PolledTransport | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class LoopRuntime:
    thread: Thread
    loop: asyncio.AbstractEventLoop
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    change_session_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def is_ready(self) -> bool:
        return self.thread.is_alive() and not self.loop.is_closed()


class DlnaState:
    ACTIVE_POLL_INTERVAL_SECONDS = 0.8
    WATCHED_IDLE_POLL_INTERVAL_SECONDS = 5.0
    TRANSPORT_POLL_EVERY = 10
    VOLUME_POLL_EVERY = 12
    MUTE_POLL_EVERY = 51
    CLIENT_INACTIVE_AFTER = timedelta(seconds=90)
    SHUTDOWN_JOIN_TIMEOUT_SECONDS = 2.0

    def __init__(self, adapter: PlexDlnaAdapter, state_change_callback: StateChangeCallback) -> None:
        self.adapter = adapter
        self.dlna = adapter.dlna
        self.state: TransportState | None = None
        self.volume: int | None = None
        self.elapsed = 0
        self.current_uri: TrackUri | None = None
        self.current_track_duration = 0
        self.muted: bool | None = None

        self._runtime: LoopRuntime | None = None
        self._thread_should_stop = False
        self._closed = False
        self.state_change_callback = state_change_callback
        self._check_all_next_loop = False
        self.last_access_time = datetime.now(UTC)

    def start_looping(self) -> None:
        if self._closed:
            return
        previous = self._runtime
        if previous is not None and previous.thread.is_alive():
            return
        if previous is not None:
            logger.info("%s state restarting loop thread", self.dlna)
        self._thread_should_stop = False
        logger.info("%s state start looping", self.dlna)
        runtime: LoopRuntime

        def run_loop() -> None:
            self.background_loop(runtime)

        loop_thread = Thread(target=run_loop, name=f"Dlna State Thread {str(self.dlna)}", daemon=True)
        runtime = LoopRuntime(thread=loop_thread, loop=asyncio.new_event_loop())
        self._runtime = runtime
        loop_thread.start()

    def background_loop(self, runtime: LoopRuntime) -> None:
        own_loop = runtime.loop
        asyncio.set_event_loop(own_loop)
        try:
            own_loop.run_until_complete(self._check_loop(runtime))
        finally:
            try:
                pending = asyncio.all_tasks(own_loop)
                if pending:
                    for task in pending:
                        task.cancel()
                    own_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                own_loop.close()

    def snapshot(self) -> RendererSnapshot:
        return RendererSnapshot(
            state=self.state,
            volume=self.volume,
            elapsed=self.elapsed,
            current_uri=self.current_uri,
            current_track_duration=self.current_track_duration,
            muted=self.muted,
        )

    def changes_since(self, before: RendererSnapshot) -> StateChange:
        return StateChange.between(before, self.snapshot())

    def _wakeup_loop(self) -> None:
        runtime = self._runtime
        if runtime is None or runtime.loop.is_closed():
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is runtime.loop:
            runtime.wake.set()
        elif runtime.loop.is_running():
            runtime.loop.call_soon_threadsafe(runtime.wake.set)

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

    def touch_access_time(self) -> None:
        self.last_access_time = datetime.now(UTC)
        self._wakeup_loop()

    async def close(self) -> None:
        self._closed = True
        self.state = TransportState.STOPPED
        self._thread_should_stop = True
        self._wake_sleeping_loop_thread()
        await asyncio.to_thread(self._join_loop_thread)

    def _wake_sleeping_loop_thread(self) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        loop_closed_meanwhile = RuntimeError
        with suppress(loop_closed_meanwhile):
            runtime.loop.call_soon_threadsafe(runtime.wake.set)

    def _join_loop_thread(self) -> None:
        runtime = self._runtime
        if runtime is not None and runtime.thread.is_alive():
            runtime.thread.join(timeout=self.SHUTDOWN_JOIN_TIMEOUT_SECONDS)

    def __repr__(self) -> str:
        return (
            f"{self.dlna.name}: state {self.state} {self.elapsed} {self.volume} "
            f"{self.muted} {self.current_track_duration} {self.current_uri}"
        )

    async def _poll[T](self, call: Awaitable[T | None] | None) -> T | None:
        if call is None:
            return None
        try:
            return await call
        except Exception as e:
            if __debug__:
                logger.debug("dlna %s state loop error: %s", self.dlna.name, str(e))
            return None

    async def check(self, client: aiohttp.ClientSession, check_count: int = 0) -> None:
        check_all = self.check_all_next_loop
        operation = self.adapter.active_operation
        wants_transport = (
            check_count % self.TRANSPORT_POLL_EVERY == 0
            or operation is not None
            or self.state == TransportState.TRANSITIONING
            or check_all
        )
        wants_volume = check_count % self.VOLUME_POLL_EVERY == 0 or check_all
        wants_mute = check_count % self.MUTE_POLL_EVERY == 0
        if check_all:
            self.check_all_next_loop = False
        position, transport, device_volume, muted = await asyncio.gather(
            self._poll(self.dlna.get_position_info(client=client)),
            self._poll(self.dlna.get_transport_info(client=client) if wants_transport else None),
            self._poll(self.dlna.get_volume(client=client) if wants_volume else None),
            self._poll(self.dlna.get_mute(client=client) if wants_mute else None),
        )
        before = self.snapshot()
        if position is not None:
            self.elapsed = position.elapsed_ms
            self.current_uri = position.track_uri
            self.current_track_duration = position.track_duration_ms
            if (
                transport is None
                and not self.changes_since(before)
                and self.state in (TransportState.TRANSITIONING, TransportState.PLAYING)
            ):
                if __debug__:
                    logger.debug("dlna %s no elapsed change? retry state", self.dlna.name)
                transport = await self._poll(self.dlna.get_transport_info(client=client))
        if transport is not None:
            self.state = transport.state
        if device_volume is not None:
            self.volume = convert_volume(device_volume, self.dlna.volume_max, self.dlna.volume_min, 100, 0, 1)
        if muted is not None:
            self.muted = muted
        changed_state = self.changes_since(before)
        polled = self._polled_transport(position, transport)
        same_operation_still_active = operation is not None and operation is self.adapter.active_operation
        if same_operation_still_active and polled is not None:
            self.state_change_callback(changed_state, polled_transport=polled)
        elif changed_state:
            self.state_change_callback(changed_state)

    @staticmethod
    def _polled_transport(position: PositionInfo | None, transport: TransportInfo | None) -> PolledTransport | None:
        if position is None or position.track_uri is None or transport is None:
            return None
        return PolledTransport(uri=position.track_uri, state=transport.state)

    @property
    def loop_interval(self) -> float:
        if self.state in (TransportState.PLAYING, TransportState.TRANSITIONING):
            return self.ACTIVE_POLL_INTERVAL_SECONDS
        if datetime.now(UTC) - self.last_access_time >= self.CLIENT_INACTIVE_AFTER:
            return settings.adapter_idle_interval
        watched_but_no_position_to_track = self.state in (TransportState.STOPPED, TransportState.NO_MEDIA_PRESENT, None)
        if watched_but_no_position_to_track:
            return self.WATCHED_IDLE_POLL_INTERVAL_SECONDS
        return self.ACTIVE_POLL_INTERVAL_SECONDS

    async def wait_for_next_loop(self, wake: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(wake.wait(), timeout=self.loop_interval)
        except TimeoutError:
            pass
        except Exception as e:
            logger.debug("Expected cleanup error during loop wait: %s", e)
        wake.clear()

    async def _check_loop(self, runtime: LoopRuntime) -> None:
        logger.debug("state loop %s begin in %s", self.dlna.name, current_thread().name)
        async with aiohttp.ClientSession() as client:
            check_count = 0
            one_batch_count = 500
            while not self._thread_should_stop:
                try:
                    async with runtime.change_session_lock:
                        await self.check(client, check_count=check_count)
                except Exception:
                    logger.exception("%s state poll failed", self.dlna.name)
                check_count += 1
                if check_count > one_batch_count:
                    check_count = 0
                await self.wait_for_next_loop(runtime.wake)
        logger.debug("%s state loop stopped", self.dlna.name)

    def update(self, change: StateUpdate) -> None:
        if self._next_values(change) is None:
            return
        runtime = self._runtime
        if runtime is None or not runtime.is_ready:
            self.start_looping()
            self._apply_update_without_loop(change)
            return
        if current_thread() is runtime.thread:
            runtime.loop.create_task(self.update_in_thread(change, runtime.change_session_lock))
        else:
            future = asyncio.run_coroutine_threadsafe(
                self.update_in_thread(change, runtime.change_session_lock), runtime.loop
            )
            future.add_done_callback(self._log_failed_update)

    def _log_failed_update(self, future: Future[None]) -> None:
        if not future.cancelled() and future.exception() is not None:
            logger.warning("%s state update failed: %r", self.dlna.name, future.exception())

    def _next_values(self, change: StateUpdate) -> tuple[TransportState | None, TrackUri | None, int] | None:
        next_values = (
            self.state if change.state is None else change.state,
            change.next_uri(self.current_uri),
            self.elapsed if change.elapsed_ms is None else change.elapsed_ms,
        )
        return None if next_values == (self.state, self.current_uri, self.elapsed) else next_values

    def _apply(self, next_state: TransportState | None, next_uri: TrackUri | None, next_elapsed: int) -> None:
        before = self.snapshot()
        self.state = next_state
        self.current_uri = next_uri
        self.elapsed = next_elapsed
        changed = self.changes_since(before)
        if changed:
            self.state_change_callback(changed)

    async def update_in_thread(self, change: StateUpdate, change_session_lock: asyncio.Lock) -> None:
        next_values = self._next_values(change)
        if next_values is None:
            return
        if __debug__:
            logger.debug("%s real update state from sub %s %s %s", self.dlna.name, *next_values)
        async with change_session_lock:
            self._apply(*next_values)

    def _apply_update_without_loop(self, change: StateUpdate) -> None:
        next_values = self._next_values(change)
        if next_values is None:
            return
        if __debug__:
            logger.debug("%s applying state update without loop %s %s %s", self.dlna.name, *next_values)
        self._apply(*next_values)
