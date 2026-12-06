import asyncio
from unittest.mock import MagicMock

import pytest

from sonoplay.dlna.discover import DlnaDiscover, SsdpDiscoveryProtocol
from sonoplay.dlna.discover import get_protocol as get_dlna_protocol
from sonoplay.plex.gdm import GDM_MULTICAST_ADDR, GDM_MULTICAST_PORT, PlexGDM
from sonoplay.plex.gdm import get_protocol as get_gdm_protocol


class _UvloopStyleUDPTransport(asyncio.BaseTransport):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append((data, addr))


async def _stop_background_send_loop(protocol: SsdpDiscoveryProtocol) -> None:
    protocol.is_connected = False
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_dlna_discover_connection_made_accepts_udp_transport_not_subclassing_datagram_transport():
    discover = MagicMock(spec=DlnaDiscover)
    protocol = get_dlna_protocol(discover)()
    transport = _UvloopStyleUDPTransport()

    assert not isinstance(transport, asyncio.DatagramTransport)
    protocol.connection_made(transport)

    assert protocol.transport is transport
    assert protocol.is_connected is True
    await _stop_background_send_loop(protocol)


def test_plex_gdm_connection_made_accepts_udp_transport_not_subclassing_datagram_transport():
    device = MagicMock()
    device.uuid = "test-uuid"
    device.model = "TestModel"
    device.name = "TestPlayer"
    gdm = PlexGDM(device)
    protocol = get_gdm_protocol(gdm)()
    transport = _UvloopStyleUDPTransport()

    assert not isinstance(transport, asyncio.DatagramTransport)
    protocol.connection_made(transport)

    assert protocol.transport is transport
    assert protocol.is_connected is True
    assert len(transport.sent) == 1
    payload, addr = transport.sent[0]
    assert addr == (GDM_MULTICAST_ADDR, GDM_MULTICAST_PORT)
    assert payload.startswith(b"HELLO * HTTP/1.0\n")
