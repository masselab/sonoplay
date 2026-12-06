import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import logging
from threading import Thread, current_thread
from typing import TYPE_CHECKING, Protocol

import aiohttp
from dotmap import DotMap

from sonoplay.dlna.transport_state import TransportState
from sonoplay.dlna.volume import convert_volume
from sonoplay.dlna.xml import extract_value, parse_timedelta
from sonoplay.settings import settings

if TYPE_CHECKING:
    from sonoplay.plex.adapters import PlexDlnaAdapter

logger = logging.getLogger(__name__)


class StateChangeCallback(Protocol):
    def __call__(
        self,
        changed_state: DotMap,
        *,
        polled_transport: tuple[str, str] | None = None,
    ) -> None: ...


class DlnaState:
    changing_attrs = ("state", "volume", "elapsed", "current_uri", "current_track_duration", "muted")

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
        self._changed_state: DotMap | None = None
        self.change_session_lock: asyncio.Lock | None = None
        self._check_all_next_loop = False
        self.looping_wait_event: asyncio.Event | None = None
        self.last_access_time = datetime.now(UTC)
        self.start_looping()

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
            or self.state == TransportState.TRANSITIONING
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
        replies_keeping_others_when_one_fails = await asyncio.gather(*checks, return_exceptions=True)
        for idx, r in enumerate(replies_keeping_others_when_one_fails):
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
            self.current_track_duration = int(parse_timedelta(position_info.TrackDuration).total_seconds() * 1000)
            if (
                not state
                and not self._changed_state
                and self.state in (TransportState.TRANSITIONING, TransportState.PLAYING)
            ):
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
            volume_value = extract_value(volume_info.get("CurrentVolume"))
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
            muted_value = extract_value(muted_info.get("CurrentMute"))
            if isinstance(muted_value, str):
                muted_value = muted_value.lower() in ("1", "true", "yes")
            self.muted = bool(muted_value)
        changed_state = self.end_change_session()
        if self.state_change_callback and changed_state is not None:
            same_operation_still_active = bool(operation_id) and operation_id == self.adapter._active_operation_id
            poll_saw_full_transport = bool(polled_uri) and bool(polled_state)
            if same_operation_still_active and poll_saw_full_transport:
                polled_transport_beyond_delta = (polled_uri, polled_state)
                self.state_change_callback(changed_state, polled_transport=polled_transport_beyond_delta)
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
            asyncio.run_coroutine_threadsafe(self.update_in_thread(state=state, uri=uri, elapsed=elapsed), loop_obj)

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
