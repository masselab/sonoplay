import asyncio
from collections.abc import Awaitable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import logging
from threading import Thread, current_thread
from typing import TYPE_CHECKING, Protocol

import aiohttp

from sonoplay.dlna.transport_state import TransportState
from sonoplay.dlna.volume import convert_volume
from sonoplay.dlna.xml import parse_timedelta
from sonoplay.plex.state_change import FieldChange, StateChange
from sonoplay.settings import settings

if TYPE_CHECKING:
    from sonoplay.plex.adapters import PlexDlnaAdapter

logger = logging.getLogger(__name__)


class StateChangeCallback(Protocol):
    def __call__(
        self,
        changed_state: StateChange,
        *,
        polled_transport: tuple[str, str] | None = None,
    ) -> None: ...


class DlnaState:
    ACTIVE_POLL_INTERVAL_SECONDS = 0.8
    WATCHED_IDLE_POLL_INTERVAL_SECONDS = 5.0
    CLIENT_INACTIVE_AFTER = timedelta(seconds=90)
    SHUTDOWN_JOIN_TIMEOUT_SECONDS = 2.0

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
        self._closed = False
        self.running_loop: asyncio.AbstractEventLoop | None = None
        self.state_change_callback = state_change_callback
        self._changed_state: StateChange | None = None
        self.change_session_lock: asyncio.Lock | None = None
        self._check_all_next_loop = False
        self.looping_wait_event: asyncio.Event | None = None
        self.last_access_time = datetime.now(UTC)

    def start_looping(self) -> None:
        if self._closed:
            return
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
        loop_thread = Thread(target=self.background_loop, name=f"Dlna State Thread {str(self.dlna)}", daemon=True)
        loop_thread.start()
        self.looping_thread = loop_thread

    def background_loop(self) -> None:
        own_loop = asyncio.new_event_loop()
        self.running_loop = own_loop
        asyncio.set_event_loop(own_loop)
        try:
            own_loop.run_until_complete(self._check_loop())
        finally:
            try:
                pending = asyncio.all_tasks(own_loop)
                if pending:
                    for task in pending:
                        task.cancel()
                    own_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                self.running_loop = None
                own_loop.close()

    def begin_change_session(self) -> None:
        self._changed_state = StateChange()

    def end_change_session(self) -> StateChange | None:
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

    @property
    def state(self) -> str | None:
        return self._state

    @state.setter
    def state(self, value: str | None) -> None:
        recording = self._changed_state
        if recording is not None and self._state != value:
            self._changed_state = replace(recording, state=FieldChange(self._state, value))
        self._state = value

    @property
    def volume(self) -> int | None:
        return self._volume

    @volume.setter
    def volume(self, value: int | None) -> None:
        recording = self._changed_state
        if recording is not None and self._volume != value:
            self._changed_state = replace(recording, volume=FieldChange(self._volume, value))
        self._volume = value

    @property
    def elapsed(self) -> int:
        return self._elapsed

    @elapsed.setter
    def elapsed(self, value: int) -> None:
        recording = self._changed_state
        if recording is not None and self._elapsed != value:
            self._changed_state = replace(recording, elapsed=FieldChange(self._elapsed, value))
        self._elapsed = value

    @property
    def current_uri(self) -> str | None:
        return self._current_uri

    @current_uri.setter
    def current_uri(self, value: str | None) -> None:
        recording = self._changed_state
        if recording is not None and self._current_uri != value:
            self._changed_state = replace(recording, current_uri=FieldChange(self._current_uri, value))
        self._current_uri = value

    @property
    def current_track_duration(self) -> int | None:
        return self._current_track_duration

    @current_track_duration.setter
    def current_track_duration(self, value: int | None) -> None:
        recording = self._changed_state
        if recording is not None and self._current_track_duration != value:
            self._changed_state = replace(
                recording, current_track_duration=FieldChange(self._current_track_duration, value)
            )
        self._current_track_duration = value

    @property
    def muted(self) -> bool | None:
        return self._muted

    @muted.setter
    def muted(self, value: bool | None) -> None:
        recording = self._changed_state
        if recording is not None and self._muted != value:
            self._changed_state = replace(recording, muted=FieldChange(self._muted, value))
        self._muted = value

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
        running_loop = self.running_loop
        looping_event = self.looping_wait_event

        if running_loop is not None and not running_loop.is_closed():

            def _wake() -> None:
                if looping_event is not None:
                    looping_event.set()

            loop_closed_meanwhile = RuntimeError
            with suppress(loop_closed_meanwhile):
                running_loop.call_soon_threadsafe(_wake)
        elif looping_event is not None:
            looping_event.set()

    def _join_loop_thread(self) -> None:
        if self.looping_thread is not None and self.looping_thread.is_alive():
            self.looping_thread.join(timeout=self.SHUTDOWN_JOIN_TIMEOUT_SECONDS)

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
        position_check_count = 1
        volume_check_count = 12
        state_check_count = 10
        muted_check_count = 51
        check_all = self.check_all_next_loop
        operation_id = self.adapter._active_operation_id
        wants_position = check_count % position_check_count == 0 or check_all
        wants_transport = (
            check_count % state_check_count == 0
            or bool(operation_id)
            or self.state == TransportState.TRANSITIONING
            or check_all
        )
        wants_volume = check_count % volume_check_count == 0 or check_all
        wants_mute = check_count % muted_check_count == 0
        if check_all:
            self.check_all_next_loop = False
        position, transport, device_volume, muted = await asyncio.gather(
            self._poll(self.dlna.get_position_info(client=client) if wants_position else None),
            self._poll(self.dlna.get_transport_info(client=client) if wants_transport else None),
            self._poll(self.dlna.get_volume(client=client) if wants_volume else None),
            self._poll(self.dlna.get_mute(client=client) if wants_mute else None),
        )
        self.begin_change_session()
        polled_uri = None
        polled_state = None
        if position is not None:
            polled_uri = position.track_uri
            self.elapsed = int(position.elapsed.total_seconds() * 1000)
            self.current_uri = position.track_uri
            self.current_track_duration = int(position.track_duration.total_seconds() * 1000)
            if (
                transport is None
                and not self._changed_state
                and self.state in (TransportState.TRANSITIONING, TransportState.PLAYING)
            ):
                if __debug__:
                    logger.debug("dlna %s no elapsed change? retry state", self.dlna.name)
                transport = await self._poll(self.dlna.get_transport_info(client=client))
        if transport is not None and transport.state:
            polled_state = transport.state
            self.state = transport.state
        if device_volume is not None:
            self.volume = convert_volume(device_volume, self.dlna.volume_max, self.dlna.volume_min, 100, 0, 1)
        if muted is not None:
            self.muted = muted
        changed_state = self.end_change_session()
        if self.state_change_callback and changed_state is not None:
            same_operation_still_active = bool(operation_id) and operation_id == self.adapter._active_operation_id
            if same_operation_still_active and polled_uri and polled_state:
                self.state_change_callback(changed_state, polled_transport=(polled_uri, polled_state))
            elif changed_state:
                self.state_change_callback(changed_state)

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
                try:
                    async with self.change_session_lock:
                        await self.check(client, check_count=check_count)
                except Exception:
                    logger.exception("%s state poll failed", self.dlna.name)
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
            future = asyncio.run_coroutine_threadsafe(
                self.update_in_thread(state=state, uri=uri, elapsed=elapsed), loop_obj
            )
            future.add_done_callback(self._log_failed_update)

    def _log_failed_update(self, future: Future[None]) -> None:
        if not future.cancelled() and future.exception() is not None:
            logger.warning("%s state update failed: %r", self.dlna.name, future.exception())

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
