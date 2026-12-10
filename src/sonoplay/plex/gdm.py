from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
import logging
import socket
from typing import Protocol, override

from sonoplay.core.net import DatagramTransportLike
from sonoplay.core.tasks import spawn
from sonoplay.plex.headers import PlexDeviceLike
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

GDM_MULTICAST_ADDR = "239.0.0.250"
GDM_MULTICAST_PORT = 32413
GDM_PORT = 32412


class Closable(Protocol):
    def close(self) -> None: ...


class GdmClientProtocol(asyncio.DatagramProtocol):
    def __init__(self, gdm: PlexGDM) -> None:
        self._gdm = gdm
        self.transport: DatagramTransportLike | None = None
        self._gdm.protocol = self
        self.is_connected = False

    @override
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if not isinstance(transport, DatagramTransportLike):
            raise TypeError(f"Expected datagram transport, got {type(transport).__name__}")
        self.transport = transport
        self.is_connected = True
        self.transport.sendto(
            f"HELLO * HTTP/1.0\n{self._gdm.client_data}".encode(), (GDM_MULTICAST_ADDR, GDM_MULTICAST_PORT)
        )

    @override
    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            message = data.decode("utf8")
        except UnicodeDecodeError:
            logger.debug("ignoring non-UTF-8 GDM packet from %s", addr[0])
            return
        if not message.startswith("M-SEARCH * HTTP/1.") or addr[0] == "127.0.0.1" or self.transport is None:
            return
        try:
            msg = f"HTTP/1.0 200 OK\n{self._gdm.client_data}"
            self.transport.sendto(msg.encode("utf8"), addr)
        except Exception as e:
            logger.warning("unable to send client message: %s", e)

    @override
    def error_received(self, exc: Exception) -> None:
        logger.error("Error received: %s", exc)

    @override
    def connection_lost(self, exc: Exception | None) -> None:
        logger.warning("Socket closed, stop the event loop")
        self.is_connected = False
        self.transport = None


def _close_quietly(closable: Closable, what: str) -> None:
    try:
        closable.close()
    except Exception as e:
        logger.debug("Expected cleanup error closing %s: %s", what, e)


def get_protocol(gdm: PlexGDM) -> Callable[[], GdmClientProtocol]:
    return partial(GdmClientProtocol, gdm)


class PlexGDM:
    def __init__(self, device: PlexDeviceLike) -> None:
        self.server_port = settings.http_port
        self.socket: socket.socket | None = None
        self.protocol: GdmClientProtocol | None = None
        self.device = device

    @property
    def client_data(self) -> str:
        data = {
            "Name": self.device.name,
            "Port": str(self.server_port),
            "Content-Type": "plex/media-player",
            "Product": self.device.model,
            "Protocol": "plex",
            "Protocol-Version": "1",
            "Protocol-Capabilities": "timeline,playback,playqueues",
            "Version": settings.platform_version,
            "Resource-Identifier": self.device.uuid,
            "Device-Class": "stb",
        }
        return "".join(f"{key}: {value}\n" for key, value in data.items())

    def init_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except Exception as e:
                logger.warning("socket reuse failed: %s", e)

            sock.bind(("", GDM_PORT))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                socket.inet_aton(GDM_MULTICAST_ADDR) + socket.inet_aton("0.0.0.0"),
            )
            sock.setblocking(False)
        except Exception:
            _close_quietly(sock, "socket")
            raise
        self.socket = sock
        return sock

    def run(self) -> None:
        socket_to_serve = self.init_socket()

        async def serve() -> None:
            if socket_to_serve is not self.socket:
                return
            await asyncio.get_running_loop().create_datagram_endpoint(get_protocol(self), sock=socket_to_serve)

        spawn(serve(), name="plex gdm")

    def stop(self) -> None:
        transport = self.protocol.transport if self.protocol else None
        if transport is not None:
            _close_quietly(transport, "transport")
        if self.socket:
            _close_quietly(self.socket, "socket")
            self.socket = None
        self.protocol = None
