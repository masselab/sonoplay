import asyncio
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
import logging
import time

import aiohttp

logger = logging.getLogger(__name__)

from dlna import devices, get_device_by_uuid, list_virtual_devices
from dlna.dlna_device import DlnaDevice
from dlna.virtual.devices import VirtualDlnaDevice
from plex.adapters import AdapterStateDict, PlexDlnaAdapter, adapter_by_device, adapters
from settings import settings
from utils import g, pms_header, subscriber_send_headers

TIMELINE_STOPPED = '<MediaContainer commandID="{command_id}">' \
                   '<Timeline type="music" state="stopped"/>' \
                   '<Timeline type="video" state="stopped"/>' \
                   '<Timeline type="photo" state="stopped"/>' \
                   '</MediaContainer>'


TIMELINE_DISCONNECTED = '<MediaContainer commandID="{command_id}" disconnected="1">' \
                        '<Timeline type="music" state="stopped"/>' \
                        '<Timeline type="video" state="stopped"/>' \
                        '<Timeline type="photo" state="stopped"/>' \
                        '</MediaContainer>'


CONTROLLABLE = 'playPause,stop,volume,shuffle,repeat,seekTo,skipPrevious,skipNext,stepBack,stepForward'

TIMELINE_PLAYING = '<MediaContainer commandID="{command_id}"><Timeline controllable="' + CONTROLLABLE + '" ' \
                   'type="music" {parameters}/><Timeline type="video" state="stopped"/><Timeline type="photo" ' \
                   'state="stopped"/></MediaContainer> '


def format_timeline_state(state: AdapterStateDict) -> str:
    """Format an adapter state dict into a Plex Timeline XML template."""
    payload = dict(state)
    payload["itemType"] = "music"
    filtered_state = {k: v for k, v in payload.items() if v is not None}
    escaped_state = {k: html_escape(v) if isinstance(v, str) else v for k, v in filtered_state.items()}
    return TIMELINE_PLAYING.format(
        parameters=" ".join([f'{k}="{v}"' for k, v in escaped_state.items()]),
        command_id="{command_id}",
    )


def _is_adapter_actively_playing(adapter: PlexDlnaAdapter | None) -> bool:
    if adapter is None or adapter.queue is None:
        return False
    return (
        adapter.state.state in ("PLAYING", "TRANSITIONING")
        or bool(adapter._active_operation_id)
        or adapter._auto_next_in_flight
    )


class SubscribeManager:
    subscribers: dict[str, list["Subscriber"]] = {}
    running: bool = True
    last_server_notify_state: dict[str, str] = {}
    _cleanup_task: asyncio.Task[None] | None = None

    @property
    def subscriber_ttl_seconds(self) -> int:
        return settings.subscriber_ttl_seconds

    def cleanup_stale_subscribers(self) -> int:
        """Remove subscribers that haven't been seen within TTL.
        
        Returns:
            Number of subscribers removed.
        """
        now = datetime.now(timezone.utc)
        ttl = timedelta(seconds=self.subscriber_ttl_seconds)
        removed_count = 0
        
        for target_uuid in list(self.subscribers.keys()):
            subs = self.subscribers.get(target_uuid, [])
            stale = []
            for sub in subs:
                last_seen = getattr(sub, 'last_seen', None)
                if last_seen is None or (now - last_seen) > ttl:
                    stale.append(sub)
            
            for sub in stale:
                subs.remove(sub)
                removed_count += 1
            
            # Clean up empty lists
            if len(subs) == 0:
                del self.subscribers[target_uuid]
                self._stop_idle_dlna_subscription(target_uuid)
        
        return removed_count

    def _stop_idle_dlna_subscription(
        self,
        target_uuid: str,
        device: DlnaDevice | VirtualDlnaDevice | None = None,
    ) -> None:
        if len(self.subscribers.get(target_uuid, [])) > 0:
            return
        adapter = adapters.get(target_uuid)
        if _is_adapter_actively_playing(adapter):
            name = device.name if device is not None else target_uuid
            logger.debug("skipping stop_subscribe for %s: adapter still active", name)
            return
        target_device = device
        if target_device is None:
            for candidate in list(devices):
                if candidate.uuid == target_uuid:
                    target_device = candidate
                    break
        if target_device is None and adapter is not None:
            target_device = adapter.dlna
        if isinstance(target_device, DlnaDevice):
            target_device.stop_subscribe()

    async def start_cleanup_task(self) -> None:
        """Start background task to periodically clean stale subscribers."""
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
    
    async def stop_cleanup_task(self) -> None:
        """Stop the background cleanup task."""
        if hasattr(self, '_cleanup_task') and self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
    
    async def _cleanup_loop(self) -> None:
        """Background loop that periodically cleans stale subscribers."""
        while self.running:
            await asyncio.sleep(60)  # Run every minute
            removed = self.cleanup_stale_subscribers()
            if removed > 0:
                logger.info("Cleaned up %d stale subscriber(s)", removed)

    def get_subscriber(self, target_uuid: str, client_uuid: str) -> "Subscriber | None":
        s = [s for s in self.subscribers.get(target_uuid, []) if s.uuid == client_uuid]
        if len(s) > 0:
            return s[0]
        return None

    def update_command_id(self, target_uuid: str, client_uuid: str, command_id: int) -> None:
        s = self.get_subscriber(target_uuid, client_uuid)
        if s is not None:
            s.command_id = command_id
            s.last_seen = datetime.now(timezone.utc)

    def touch_subscriber(self, uuid: str) -> None:
        now = datetime.now(timezone.utc)
        for subs in self.subscribers.values():
            for sub in subs:
                if sub.uuid == uuid:
                    sub.last_seen = now
                    sub.reset_backoff()

    async def add_subscriber(self,
                       target_uuid: str,
                       client_uuid: str,
                       host: str,
                       port: int,
                       protocol: str = "http",
                       command_id: int = 0) -> None:
        logger.info("add sub %s to %s", client_uuid, target_uuid)
        s = self.get_subscriber(target_uuid, client_uuid)
        if s is not None:
            s.update_connection(host=host, port=port, protocol=protocol, command_id=command_id)
            return
        l = self.subscribers.get(target_uuid, [])
        l.append(Subscriber(client_uuid, host, port, self, protocol, command_id))
        self.subscribers[target_uuid] = l

    async def remove_subscriber(self, uuid: str, target_uuid: str | None = None) -> None:
        logger.info("remove sub %s from %s", uuid, target_uuid)
        for tu in [target_uuid] if target_uuid is not None else list(self.subscribers.keys()):
            l = self.subscribers.get(tu, [])
            remove = None
            for s in l:
                if s.uuid == uuid:
                    remove = s
                    break
            if remove is not None and remove in l:
                l.remove(remove)
            if len(l) == 0:
                device = await get_device_by_uuid(tu)
                if device is not None:
                    self._stop_idle_dlna_subscription(tu, device=device)

    def stop(self) -> None:
        self.running = False

    async def notify_server(self) -> None:
        target_devices: list[DlnaDevice | VirtualDlnaDevice] = list(devices)
        target_devices.extend(list_virtual_devices())
        await asyncio.gather(
            *[self.notify_server_device(device) for device in target_devices],
            return_exceptions=True,
        )

    async def notify_server_device(self, device: DlnaDevice | VirtualDlnaDevice, force: bool = False) -> None:
        subs = self.subscribers.get(device.uuid, [])
        if len(subs) == 0 and not force:
            return
        adapter = await adapter_by_device(device)
        if adapter.plex_lib is None or adapter.queue is None:
            return
        if adapter.no_notice and not force:
            logger.debug("ignore sub notice for server")
            return
        if adapter.plex_state is None:
            return
        if self.last_server_notify_state.get(device.uuid, "") == adapter.plex_state == "stopped" and not force:
            return
        self.last_server_notify_state[device.uuid] = adapter.plex_state
        pms_state = await adapter.get_pms_state()
        if not pms_state or pms_state.get('state', None) is None:
            return
        params: dict[str, str | int] = {k: v for k, v in pms_state.items() if isinstance(v, (str, int))}
        params.update(pms_header(device))
        timeline_url = adapter.plex_lib.get_timeline()
        try:
            async with g.http.get(timeline_url, params=params) as res:
                try:
                    res.raise_for_status()
                except Exception as e:
                    body = await res.text()
                    logger.error("notify server error: %s, %s, %s", e, body, params)
        except asyncio.TimeoutError:
            logger.debug("notify server timeout for %s", device.name)
        except Exception as e:
            logger.warning("notify server failed for %s: %s", device.name, e)

    async def notify(self) -> None:
        await self.notify_server()
        target_devices: list[DlnaDevice | VirtualDlnaDevice] = list(devices)
        target_devices.extend(list_virtual_devices())
        tasks = [self.notify_device(device) for device in target_devices]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for device, result in zip(target_devices, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning("notify device failed for %s: %s", device.name, result)

    async def msg_for_device(self, device: DlnaDevice | VirtualDlnaDevice) -> str | None:
        adapter = await adapter_by_device(device)
        if adapter.no_notice:
            return None
        transitioning = adapter.queue is not None and (
            adapter._transport_state_override is not None or adapter._auto_next_in_flight
        )
        if not transitioning and (
            adapter.state.state in ("STOPPED", "NO_MEDIA_PRESENT", None) or adapter.queue is None
        ):
            return TIMELINE_STOPPED
        state = await adapter.get_state()
        if not state or state.get('state', None) is None:
            return TIMELINE_STOPPED
        return format_timeline_state(state)

    async def notify_device(self, device: DlnaDevice | VirtualDlnaDevice) -> None:
        subs = self.subscribers.get(device.uuid, [])
        adapter = await adapter_by_device(device)
        if adapter.no_notice:
            logger.debug("ignore sub notice for %s", adapter.dlna.name)
            return
        msg = await self.msg_for_device(device)
        if msg is None:
            return
        await asyncio.gather(*[sub.send(msg, device) for sub in subs])

    async def notify_device_disconnected(self, device: DlnaDevice | VirtualDlnaDevice) -> None:
        subs = list(self.subscribers.get(device.uuid, []))
        if subs:
            await asyncio.gather(
                *[sub.send(TIMELINE_DISCONNECTED, device) for sub in subs],
                return_exceptions=True,
            )
            await asyncio.gather(
                *[self.remove_subscriber(sub.uuid, target_uuid=device.uuid) for sub in subs],
                return_exceptions=True,
            )
        else:
            self._stop_idle_dlna_subscription(device.uuid, device=device)

    async def start(self) -> None:
        await self.notify()
        while self.running:
            await asyncio.sleep(settings.plex_notify_interval)
            wait_timeout = settings.plex_notify_interval * 10
            try:
                target_devices = []
                none_uuids = []
                for u, l in self.subscribers.items():
                    if len(l) > 0:
                        d = await get_device_by_uuid(u)
                        if d is not None:
                            target_devices.append(d)
                        else:
                            none_uuids.append(u)
                for u in none_uuids:
                    if u in self.subscribers:
                        del self.subscribers[u]
                if len(target_devices) == 0:
                    continue
                wait_tasks = []
                for device in target_devices:
                    adapter = await adapter_by_device(device)
                    wait_tasks.append(asyncio.create_task(adapter.wait_for_event(wait_timeout)))
                done, pending = await asyncio.wait(wait_tasks,
                                                   timeout=wait_timeout,
                                                   return_when=asyncio.FIRST_COMPLETED)
                # Cancel leftover waiters so they don't pile up in each
                # adapter's wait_state_change_events between iterations.
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.exceptions.TimeoutError:
                pass
            try:
                await self.notify()
            except Exception as e:
                logger.error("subscribe notify error: %s", e)


class Subscriber:

    BACKOFF_DELAYS: tuple[float, ...] = (2.0, 4.0, 8.0, 15.0, 30.0)

    def __init__(
        self,
        uuid: str,
        host: str,
        port: int,
        manager: SubscribeManager,
        protocol: str = "http",
        command_id: int = 0,
    ) -> None:
        self.uuid = uuid
        self.host = host
        self.port = port
        self.protocol = protocol
        self.command_id = command_id
        self.url = f"{protocol}://{host}:{port}/:/timeline"
        self.manager = manager
        self.last_seen = datetime.now(timezone.utc)
        self.consecutive_errors = 0
        self._backoff_until: float = 0.0

    def reset_backoff(self) -> None:
        self.consecutive_errors = 0
        self._backoff_until = 0.0

    def update_connection(self, host: str, port: int, protocol: str, command_id: int) -> None:
        self.host = host
        self.port = port
        self.protocol = protocol
        self.command_id = command_id
        self.url = f"{protocol}://{host}:{port}/:/timeline"
        self.reset_backoff()
        self.last_seen = datetime.now(timezone.utc)

    async def send(self, msg: str, device: DlnaDevice | VirtualDlnaDevice) -> None:
        if time.monotonic() < self._backoff_until:
            return
        msg = msg.format(command_id=self.command_id)
        try:
            async with g.http.post(
                self.url,
                data=msg,
                headers=subscriber_send_headers(device),
                timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                response.raise_for_status()
                self.reset_backoff()
                self.last_seen = datetime.now(timezone.utc)
        except Exception as e:
            self.consecutive_errors += 1
            delay = self.BACKOFF_DELAYS[min(self.consecutive_errors - 1, len(self.BACKOFF_DELAYS) - 1)]
            self._backoff_until = time.monotonic() + delay
            logger.debug(
                "subscriber send error %s (errors=%d, backoff=%.1fs): %s",
                self,
                self.consecutive_errors,
                delay,
                e,
            )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Subscriber):
            return NotImplemented
        return self.uuid == other.uuid

    def __repr__(self) -> str:
        return f"{self.host}:{self.port}"


sub_man = SubscribeManager()

