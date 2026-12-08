import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
import logging
import socket
import time
from typing import override

from sonoplay.core.net import DatagramTransportLike
from sonoplay.core.tasks import spawn
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

SSDP_BROADCAST_PORT = 1900
SSDP_BROADCAST_ADDR = "239.255.255.250"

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


def guess_local_ip() -> str:
    if settings.host_ip and settings.host_ip not in ("0.0.0.0", "127.0.0.1"):
        return settings.host_ip
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except Exception:
        return "0.0.0.0"


def ensure_host_ip() -> str | None:
    if settings.host_ip in (None, "0.0.0.0"):
        detected = guess_local_ip()
        if detected != "0.0.0.0":
            settings.host_ip = detected
            logger.info("detected local host ip %s", detected)
    return None if settings.host_ip == "0.0.0.0" else settings.host_ip


class SsdpDiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, discover: "DlnaDiscover") -> None:
        self._discover = discover
        self.transport: DatagramTransportLike | None = None
        self._discover.protocol = self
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
            info = [a.split(":", 1) for a in data.decode("UTF-8").split("\r\n")[1:]]
            device = dict([(a[0].strip().lower(), a[1].strip()) for a in info if len(a) >= 2])
        except (UnicodeDecodeError, ValueError) as e:
            logger.debug("SSDP parse error from %s: %s", addr, e)
            return
        location = device.get("location")
        if not location:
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


def get_protocol(discover: "DlnaDiscover") -> Callable[[], SsdpDiscoveryProtocol]:
    return partial(SsdpDiscoveryProtocol, discover)


class DlnaDiscover:
    def __init__(self, new_device_callback: Callable[[str], Awaitable[None]]) -> None:
        self.new_device_callback = new_device_callback
        self.protocol: SsdpDiscoveryProtocol | None = None
        self.socket: socket.socket | None = None
        self._pending_locations: set[str] = set()
        self._recently_seen_locations: dict[str, float] = {}

    def _cleanup_recently_seen(self) -> None:
        now = time.time()
        expired = [
            loc for loc, ts in self._recently_seen_locations.items() if (now - ts) >= RECENTLY_SEEN_THROTTLE_SECS * 2
        ]
        for loc in expired:
            del self._recently_seen_locations[loc]

    async def on_new_device(self, location_url: str | None) -> None:
        if not location_url:
            return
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

    def init_socket(self) -> None:
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except Exception as e:
            logger.warning("socket reuse failed: %s", e)

        self.socket.bind(("", SSDP_BROADCAST_PORT + 10))
        self.socket.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)

        local_ip = guess_local_ip()
        try:
            if local_ip != "0.0.0.0":
                self.socket.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
                self.socket.setsockopt(
                    socket.IPPROTO_IP,
                    socket.IP_ADD_MEMBERSHIP,
                    socket.inet_aton(SSDP_BROADCAST_ADDR) + socket.inet_aton(local_ip),
                )
                logger.info("dlna discover using local ip %s", local_ip)
            else:
                raise ValueError("no routable local ip detected")
        except Exception as e:
            logger.warning("dlna discover set iface failed %s: %s", local_ip, e)
            self.socket.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                socket.inet_aton(SSDP_BROADCAST_ADDR) + socket.inet_aton("0.0.0.0"),
            )

        self.socket.setblocking(False)

    async def _location_url_retry_loop(self) -> None:
        while True:
            try:
                if settings.location_url:
                    self._recently_seen_locations.pop(settings.location_url, None)
                    await self.on_new_device(settings.location_url)
            except Exception as e:
                logger.warning("location_url retry failed: %s", e)
            await asyncio.sleep(30)

    async def discover(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if settings.location_url is not None and len(settings.location_url) > 0:
            spawn(self._location_url_retry_loop(), name="location_url_retry")
            return
        self.init_socket()
        if loop is None:
            loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(get_protocol(self), sock=self.socket)
