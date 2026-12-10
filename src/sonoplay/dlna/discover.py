from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
import logging
import socket
import time
from typing import override

from sonoplay.core.host_ip import host_ip_source
from sonoplay.core.ids import HostIp, LocationUrl, parse_location_url
from sonoplay.core.net import DatagramTransportLike
from sonoplay.core.tasks import spawn
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

SSDP_BROADCAST_PORT = 1900
SSDP_BROADCAST_ADDR = "239.255.255.250"
ANY_INTERFACE = "0.0.0.0"

SSDP_SEARCH_TARGETS = [
    "ssdp:all",
    "upnp:rootdevice",
    "urn:schemas-upnp-org:device:MediaRenderer:1",
    "urn:schemas-upnp-org:service:AVTransport:1",
]


SEND_INTERVAL_SECS = 30
RECENTLY_SEEN_THROTTLE_SECS = 60


def build_msearch(st: str) -> str:
    params = [
        "M-SEARCH * HTTP/1.1",
        f"HOST: {SSDP_BROADCAST_ADDR}:{SSDP_BROADCAST_PORT}",
        'MAN: "ssdp:discover"',
        "MX: 2",
        f"ST: {st}",
        "",
        "",
    ]
    return "\r\n".join(params)


class SsdpDiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, discover: DlnaDiscover) -> None:
        self._discover = discover
        self.transport: DatagramTransportLike | None = None
        self.is_connected: bool = False

    @override
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if not isinstance(transport, DatagramTransportLike):
            raise TypeError(f"Expected datagram transport, got {type(transport).__name__}")
        self.transport = transport
        self.is_connected = True
        logger.info("dlna discover connected")
        spawn(self.send_loop(), name="ssdp search")

    async def send_loop(self) -> None:
        while self.is_connected and self.transport is not None:
            for st in SSDP_SEARCH_TARGETS:
                msg = build_msearch(st)
                self.transport.sendto(msg.encode("UTF-8"), (SSDP_BROADCAST_ADDR, SSDP_BROADCAST_PORT))
                await asyncio.sleep(0)
            await asyncio.sleep(SEND_INTERVAL_SECS)

    @override
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            header_lines = data.decode("UTF-8").split("\r\n")[1:]
        except UnicodeDecodeError as e:
            logger.debug("SSDP parse error from %s: %s", addr, e)
            return
        headers = (line.partition(":") for line in header_lines)
        device = {name.strip().lower(): value.strip() for name, separator, value in headers if separator}
        raw_location = device.get("location")
        if not raw_location:
            return
        location = parse_location_url(raw_location)
        if location is None:
            logger.debug("SSDP announcement from %s has an unusable LOCATION %r", addr, raw_location)
            return
        spawn(self._discover.on_new_device(location), name=f"ssdp device {location}")

    @override
    def error_received(self, exc: Exception) -> None:
        logger.error("Error received: %s", exc)

    @override
    def connection_lost(self, exc: Exception | None) -> None:
        logger.warning("Socket closed, stop the event loop")
        self.is_connected = False
        self.transport = None


def _join_ssdp_multicast_group(sock: socket.socket, interface_ip: str) -> None:
    membership = socket.inet_aton(SSDP_BROADCAST_ADDR) + socket.inet_aton(interface_ip)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)


def _join_on_interface(sock: socket.socket, local_ip: HostIp | None) -> None:
    if local_ip is None:
        logger.warning("dlna discover set iface failed: no routable local ip detected")
        _join_ssdp_multicast_group(sock, ANY_INTERFACE)
        return
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
        _join_ssdp_multicast_group(sock, local_ip)
        logger.info("dlna discover using local ip %s", local_ip)
    except OSError as e:
        logger.warning("dlna discover set iface failed %s: %s", local_ip, e)
        _join_ssdp_multicast_group(sock, ANY_INTERFACE)


def get_protocol(discover: DlnaDiscover) -> Callable[[], SsdpDiscoveryProtocol]:
    return partial(SsdpDiscoveryProtocol, discover)


class DlnaDiscover:
    def __init__(self, new_device_callback: Callable[[LocationUrl], Awaitable[None]]) -> None:
        self.new_device_callback = new_device_callback
        self._pending_locations: set[LocationUrl] = set()
        self._recently_seen_locations: dict[LocationUrl, float] = {}

    def _cleanup_recently_seen(self) -> None:
        now = time.time()
        self._recently_seen_locations = {
            loc: ts for loc, ts in self._recently_seen_locations.items() if (now - ts) < RECENTLY_SEEN_THROTTLE_SECS * 2
        }

    async def on_new_device(self, location_url: LocationUrl) -> None:
        if location_url in self._pending_locations:
            return
        now = time.time()
        last_seen = self._recently_seen_locations.get(location_url)
        if last_seen is not None and (now - last_seen) < RECENTLY_SEEN_THROTTLE_SECS:
            return

        if len(self._recently_seen_locations) > 100:
            self._cleanup_recently_seen()

        self._pending_locations.add(location_url)
        self._recently_seen_locations[location_url] = now
        try:
            await self.new_device_callback(location_url)
        finally:
            self._pending_locations.discard(location_url)

    def init_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except Exception as e:
            logger.warning("socket reuse failed: %s", e)

        sock.bind(("", SSDP_BROADCAST_PORT + 10))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)

        _join_on_interface(sock, host_ip_source.multicast_interface())
        sock.setblocking(False)
        return sock

    async def _location_url_retry_loop(self) -> None:
        while True:
            try:
                if settings.location_url:
                    self._recently_seen_locations.pop(settings.location_url, None)
                    await self.on_new_device(settings.location_url)
            except Exception as e:
                logger.warning("location_url retry failed: %s", e)
            await asyncio.sleep(30)

    async def discover(self) -> None:
        if settings.location_url:
            spawn(self._location_url_retry_loop(), name="location_url_retry")
            return
        await asyncio.get_running_loop().create_datagram_endpoint(get_protocol(self), sock=self.init_socket())
